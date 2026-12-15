"""Structured wide expert-parallelism (wide-ep) deployment adapter (NVIDIA GPU and Intel XPU).

Upstream ``guides/wide-ep`` renders a fixed P/D topology per accelerator: NVIDIA GPU uses a
``DisaggregatedSet`` (prefill DP16 + decode DP16), Intel XPU uses a ``LeaderWorkerSet`` (prefill
TP2 + decode TP2 with EP) over a DRA claim. AMD GPU is upstream-``validated`` too, but Lens has no
registered hardware profile for it yet (see ``llm_d_lens.hardware.profiles``), so only ``gpu`` and
``xpu`` are rendered here; ``discover()`` reports the variants actually available.

Unlike ``pd_disaggregation.py`` this adapter does not expose per-role replica/tensor-parallel
overrides. Guide planning instead sizes the expert-parallel ranks of each DisaggregatedSet role
(``plan_wide_ep_topology``) from the model's expert layout, accelerator memory and cluster card
count, and switches to generic all-to-all/MoE kernels when the accelerator lacks DeepEP/DeepGEMM
support. With enough capable hardware the upstream topology is kept unchanged.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import math
import os
import re
import shutil
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from llm_d_lens.cluster.registry import validate_container_image_ref
from llm_d_lens.configuration.manifest_facts import is_model_server_container, workload_roles
from llm_d_lens.configuration.router_compatibility import compatible_router_values
from llm_d_lens.core.hashing import stable_hash
from llm_d_lens.deploy.data_plane import _deep_merge, router_data_plane_args, router_data_plane_effective_values
from llm_d_lens.deploy.guide_runtime import (
    apply_runtime_overrides,
    configure_model_server,
    remove_runtime_argument,
    runtime_argument,
    scalar,
)
from llm_d_lens.deploy.providers import deployment_bundle
from llm_d_lens.deploy.providers.deployment_bundle import (
    install_deployment_bundle,
    subprocess_bundle_runner,
)
from llm_d_lens.deploy.providers.gpu_selection import gpu_device_selectors
from llm_d_lens.deploy.providers.guide_adapter import (
    GuideDefinition,
    GuideDeploymentArtifact,
    ValidationResult,
)
from llm_d_lens.deploy.providers.hardware_profile import (
    active_profile,
    apply_runtime_class,
    default_guide_variant,
    guide_overlays,
    requires_dra_claim,
)
from llm_d_lens.deploy.providers.model_cache_environment import model_cache_environment
from llm_d_lens.deploy.providers.storage_mount import resolve_mount
from llm_d_lens.infrastructure.storage.paths import prism_temp_root
from llm_d_lens.versions import router_chart_version

_RELEASE_NAME = "wide-ep"
# Upstream-validated accelerators (see guide.yaml support table). Each one resolves through the
# same generic guide_overlays()/active_profile() path as every other guide; one without a
# registered Lens hardware profile (see llm_d_lens.hardware.profiles) simply has no overlay
# variants to discover, the same failure mode as any other guide missing an accelerator overlay.
_VALIDATED_ACCELERATORS = ("gpu", "amd", "xpu")

logger = logging.getLogger(__name__)
_HF_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_DTYPE_BYTES = {"F64": 8, "I64": 8, "F32": 4, "I32": 4, "BF16": 2, "F16": 2, "I16": 2, "I8": 1, "U8": 1, "BOOL": 1}
_MODEL_FACTS: dict[str, dict] = {}
# Share of each accelerator that weights may occupy; the rest is left for KV cache and activations.
_WEIGHT_BUDGET = 0.63
_RANK_PORT = re.compile(r"(?:^|-)rank(\d+)$")
_TP_CHOICES = (1, 2, 4, 8, 16)
_MAX_PODS = 32
WIDE_EP_OBJECTIVES = ("min-accelerators", "kv-headroom")
_RELEASE_TAG = re.compile(r":v?(\d+)\.(\d+)\.(\d+)(?![\w.])")
# The upstream NVIDIA script enables DeepSeek-R1 tool calling; these flags break other model families.
_DEEPSEEK_TOOLING_ARGUMENTS = ("enable-auto-tool-choice", "tool-call-parser", "chat-template")


class WideEpAdapter:
    published_manifest_lifecycle = True

    def __init__(
        self,
        command_runner,
        guide_root: Path,
        namespace_prefix: str,
        timeout: int,
        helm_path: Path,
        kubeconfig: str | None,
        accelerator: str | None = None,
    ) -> None:
        self._runner = command_runner
        self._accelerator = accelerator
        self._sources = guide_overlays(guide_root, "wide-ep", accelerator=accelerator)
        self._root = prism_temp_root("prism-wide-ep-overlays")
        self._namespace_prefix = namespace_prefix
        self._timeout = timeout
        self._helm_path = helm_path
        self._environment = {**os.environ, "KUBECONFIG": kubeconfig} if kubeconfig else None
        self._guide_root = guide_root
        self._bundle_command_runner = subprocess_bundle_runner(
            helm_path,
            Path(getattr(command_runner, "_kubectl_path", "kubectl")),
            self._environment,
        )
        profile = active_profile(accelerator)
        variant = profile.upstream_variant if profile else None
        accelerators = [variant] if variant in _VALIDATED_ACCELERATORS else []
        self._definition = GuideDefinition(
            "wide-ep",
            "local-wide-ep",
            stable_hash({"sources": {name: str(path) for name, path in self._sources.items()}}),
            "supported-core",
            {
                "variants": sorted(self._sources),
                "default_variant": (
                    default_guide_variant(self._sources, guide="wide-ep", accelerator=self._accelerator)
                    if any(name in self._sources for name in (".", "base"))
                    else ""
                ),
                "accelerators": accelerators,
                "structured_custom_parameters": True,
            },
        )

    def discover(self):
        return self._definition

    def register_restored_namespace(self, namespace: str) -> None:
        register = getattr(self._runner, "register_restored_namespace", None)
        if callable(register):
            register(namespace)

    def validate_inputs(self, definition, cluster_snapshot, overrides):
        try:
            parameters = self._parameters(overrides)
        except ValueError as error:
            return ValidationResult(False, [str(error)])
        source = self._sources.get(parameters["variant"])
        if source is None:
            return ValidationResult(
                False, [f"unsupported wide-ep variant for this accelerator: {parameters['variant']}"]
            )
        if not source.is_dir():
            return ValidationResult(False, ["wide-ep variant source is unavailable for this accelerator"])
        return ValidationResult(True)

    def _parameters(self, overrides) -> dict[str, Any]:
        model, runtime = overrides.get("model") or {}, overrides.get("runtime") or {}
        if not model.get("name"):
            raise ValueError("wide-ep requires model.name and a tagged runtime.image")
        image = validate_container_image_ref(runtime.get("image"), field="runtime.image", allow_empty=False) or ""
        variant = str(
            overrides.get("guideVariant")
            or default_guide_variant(self._sources, guide="wide-ep", accelerator=self._accelerator)
        )
        mount_path = runtime.get("mountPath") or ""
        if not isinstance(mount_path, str) or (mount_path and not mount_path.startswith("/")):
            raise ValueError("runtime.mountPath must be an absolute host path")
        return {
            "variant": variant,
            "model": model["name"],
            "image": image,
            "mount_path": mount_path,
            "environment": runtime.get("environment") if isinstance(runtime.get("environment"), dict) else {},
            "custom_parameters": overrides.get("customParameters") or [],
        }

    async def render(self, definition, overrides):
        parameters = self._parameters(overrides)
        parameters["resolved_mount"] = await resolve_mount(
            overrides.get("runtime") or {},
            cluster_id=overrides.get("_cluster_id"),
            namespace=overrides.get("_deployment_namespace"),
        )
        digest = stable_hash(parameters)
        directory = self._root / digest
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        process = await asyncio.create_subprocess_exec(
            "kubectl",
            "kustomize",
            str(self._sources[parameters["variant"]]),
            env=self._environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode:
            raise ValueError(f"Kustomize render failed: {stderr.decode(errors='replace').strip()}")
        documents = [item for item in yaml.safe_load_all(stdout) if isinstance(item, dict)]
        workloads = workload_roles(documents)
        workload_names = list(dict.fromkeys(str(item["name"]) for item in workloads if item["name"]))
        resolved_mount = parameters["resolved_mount"]
        model_source = resolved_mount["model_source"] if resolved_mount else "shared-path"
        cache_mounted = bool(resolved_mount or parameters["mount_path"])
        for workload in workloads:
            role = workload["role"]
            container = next(
                (item for item in workload["pod"].get("containers", []) if is_model_server_container(item)),
                None,
            )
            if container is None:
                continue
            served_from = "/model-cache" if cache_mounted and model_source == "shared-path" else parameters["model"]
            configure_model_server(container, served_from, 0, parameters["model"], False)
            apply_runtime_overrides(
                container,
                [
                    {"kind": "argument", "name": custom["name"], "value": scalar(custom["value"])}
                    for custom in parameters["custom_parameters"]
                    if custom["target"] in {role, "both"} and custom["kind"] == "argument"
                ],
            )
            environment = list(container.get("env") or [])
            for name, value in sorted(parameters["environment"].items()):
                if value:
                    environment = self._set_environment(environment, name, value)
            for custom in parameters["custom_parameters"]:
                if custom["target"] in {role, "both"} and custom["kind"] != "argument":
                    environment = self._set_environment(environment, custom["name"], custom["value"])
            for name, value in model_cache_environment(model_source, cache_mounted=cache_mounted).items():
                environment = self._set_environment(environment, name, value)
            container["env"] = environment
            container["image"] = parameters["image"]
            if resolved_mount or parameters["mount_path"]:
                volume_source = (
                    resolved_mount["volume_source"]
                    if resolved_mount
                    else {"hostPath": {"path": parameters["mount_path"], "type": "DirectoryOrCreate"}}
                )
                workload["pod"].setdefault("volumes", []).append({"name": "model-cache", **volume_source})
                container.setdefault("volumeMounts", []).append(
                    {
                        "name": "model-cache",
                        "mountPath": "/model-cache",
                        "readOnly": resolved_mount["read_only"] if resolved_mount else True,
                    }
                )
            apply_runtime_class(workload["pod"], accelerator=self._accelerator)
        # DRA request counts (Intel XPU) are sized by the Wide-EP planner; only the vendor
        # device selector is added here.
        if requires_dra_claim(accelerator=self._accelerator):
            selectors = gpu_device_selectors(accelerator=self._accelerator)
            if selectors:
                for claim in (item for item in documents if item.get("kind") == "ResourceClaimTemplate"):
                    for request in claim["spec"]["spec"]["devices"]["requests"]:
                        request.setdefault("exactly", {}).setdefault("selectors", []).extend(selectors)
        manifest = directory / "manifest.yaml"
        manifest.write_text(yaml.safe_dump_all(documents, sort_keys=False), encoding="utf-8")
        return GuideDeploymentArtifact(
            guide_id=self._definition.guide_id,
            artifact_hash=digest,
            manifest_ref=str(manifest),
            source_ref=self._definition.source_ref,
            guide_content_hash=self._definition.content_hash,
            manifest_checksum=stable_hash({"parameters": parameters}),
            deployment_contract={
                "data_plane_kind": "llm-d-router",
                "readinessDeployments": workload_names,
            },
        )

    async def deploy(self, artifact, context):
        from llm_d_lens.deploy.providers.kubernetes import ensure_namespace_accessible

        namespace = context["namespace"]
        await ensure_namespace_accessible(self._runner, namespace)
        model_secret = (context.get("deployment_policy") or {}).get("model_secret") or {}
        if "endpoint" not in artifact.deployment_contract and model_secret.get("mode") == "existing-secret":
            await self._runner.copy_model_secret(namespace, model_secret["sourceNamespace"], model_secret["sourceName"])
        provenance = context.get("provenance")
        cluster_id = provenance.get("cluster_server_id") if isinstance(provenance, Mapping) else None
        environment, kubectl_path = deployment_bundle.adapter_kubectl_context(self)
        strip_rbac = await deployment_bundle.resolve_helm_rbac_mode(
            namespace,
            cluster_id=cluster_id,
            environment=environment,
            kubectl_path=kubectl_path,
        )
        bundle = artifact.deployment_contract.get("deploymentBundle")
        reproducibility = {}
        if bundle is not None:
            reproducibility = await install_deployment_bundle(
                bundle,
                guide=artifact.guide_id,
                source_commit=str(artifact.source_ref or ""),
                namespace=namespace,
                command_runner=self._bundle_command_runner,
                output_root=Path(artifact.manifest_ref or "").parent / "deployment-bundle",
                effective_values_content=router_data_plane_effective_values(
                    bundle["helm"]["values"][-1]["content"], context
                ),
                effective_values_name="router-effective-wide-ep.yaml",
                strip_metrics_auth_rbac=strip_rbac,
            )
        else:
            base_values = self._guide_root / "guides/recipes/router/base.values.yaml"
            guide_values = self._guide_root / "guides/wide-ep/router/wide-ep.values.yaml"
            accelerator_values = self._guide_root / "guides/wide-ep/router" / f"{self._accelerator}.values.yaml"
            merged = yaml.safe_load(base_values.read_text(encoding="utf-8"))
            merged = _deep_merge(merged, yaml.safe_load(guide_values.read_text(encoding="utf-8")))
            if accelerator_values.is_file():
                accelerator_content = yaml.safe_load(accelerator_values.read_text(encoding="utf-8"))
                if accelerator_content:
                    merged = _deep_merge(merged, accelerator_content)
            compatible = compatible_router_values(merged, router_chart_version())
            values_path = Path(artifact.manifest_ref).parent / "router-wide-ep.yaml"
            values_path.write_text(
                yaml.safe_dump(compatible if compatible != merged else merged, sort_keys=False), encoding="utf-8"
            )
            helm_command = [
                str(self._helm_path),
                "upgrade",
                "--install",
                _RELEASE_NAME,
                "oci://ghcr.io/llm-d/charts/llm-d-router-standalone",
                "--namespace",
                namespace,
                "--version",
                router_chart_version(),
                "--values",
                str(base_values),
                "--values",
                str(values_path),
                *router_data_plane_args(context),
            ]
            if strip_rbac:
                with deployment_bundle.helm_metrics_auth_post_renderer(
                    namespace, helm_bin=self._helm_path
                ) as post_renderer:
                    helm = await asyncio.create_subprocess_exec(
                        *helm_command,
                        *post_renderer.helm_args(),
                        env=post_renderer.subprocess_env(environment),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    helm_stdout, helm_stderr = await helm.communicate()
            else:
                helm = await asyncio.create_subprocess_exec(
                    *helm_command,
                    env=environment,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                helm_stdout, helm_stderr = await helm.communicate()
            if helm.returncode:
                raise RuntimeError((helm_stderr or helm_stdout).decode(errors="replace").strip())
        status, stdout, stderr = await self._runner(
            ["kubectl", "apply", "--namespace", namespace, "--filename", artifact.manifest_ref]
        )
        if status != 0:
            raise RuntimeError((stderr or stdout).strip())
        return {
            "namespace": namespace,
            "artifact_hash": artifact.artifact_hash,
            "apply_output": stdout,
            **reproducibility,
        }

    @staticmethod
    def _workload_resources(artifact) -> list[tuple[str, str]]:
        manifest_ref = getattr(artifact, "manifest_ref", None)
        if not manifest_ref or not Path(manifest_ref).is_file():
            return []
        documents = [item for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8")) if item]
        resources = []
        for workload in workload_roles(documents):
            item = (str(workload["kind"]), str(workload["name"]))
            if item[1] and item not in resources:
                resources.append(item)
        return resources

    async def _readiness_deployments(self, execution) -> list[str]:
        artifact = execution.get("_artifact")
        resources = self._workload_resources(artifact) if artifact is not None else []
        if resources:
            return [name for _kind, name in resources]
        contract = artifact.deployment_contract if isinstance(artifact, GuideDeploymentArtifact) else {}
        names = [str(name) for name in contract.get("readinessDeployments") or []]
        if names:
            return names
        namespace = str(execution["namespace"])
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "deployments", "--namespace", namespace, "--output", "json"]
        )
        if status != 0:
            return []
        return [
            str(item["metadata"]["name"])
            for item in json.loads(stdout).get("items", [])
            if str(item["metadata"]["name"]).endswith(("prefill", "decode"))
        ]

    async def readiness(self, execution):
        namespace = execution["namespace"]
        artifact = execution.get("_artifact")
        resources = self._workload_resources(artifact) if artifact is not None else []
        if not resources:
            resources = [("Deployment", name) for name in await self._readiness_deployments(execution)]
        for kind, name in resources:
            if kind == "Deployment":
                command = [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{name}",
                    "--namespace",
                    namespace,
                    f"--timeout={self._timeout}s",
                ]
            else:
                command = [
                    "kubectl",
                    "wait",
                    f"{kind.lower()}/{name}",
                    "--namespace",
                    namespace,
                    "--for=condition=Available",
                    f"--timeout={self._timeout}s",
                ]
            status, stdout, stderr = await self._runner(command)
            if status != 0:
                return ValidationResult(False, [(stderr or stdout).strip()])
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "service", "--namespace", namespace, "--output", "json"]
        )
        if status != 0:
            return ValidationResult(False, [(stderr or stdout).strip()])
        services = json.loads(stdout).get("items", [])
        service = next(
            (
                item
                for item in services
                if any(token in item["metadata"]["name"] for token in ("epp", "gateway", "inference", "router"))
            ),
            None,
        )
        if service is None:
            return ValidationResult(False, ["wide-ep routing service was not discovered"])
        port = next(
            (
                item["port"]
                for item in service["spec"].get("ports", [])
                if item.get("name") in {"http", "default", "web"} or item.get("port") == 80
            ),
            None,
        )
        if port is None:
            return ValidationResult(False, ["wide-ep routing service has no HTTP port"])
        execution["endpoint_url"] = f"http://{service['metadata']['name']}.{namespace}.svc:{port}"
        return ValidationResult(True)

    async def diagnostics(self, execution):
        namespace = execution["namespace"]
        artifact = execution.get("_artifact")
        manifest_ref = getattr(artifact, "manifest_ref", None)
        documents = (
            [
                item
                for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8"))
                if isinstance(item, dict)
            ]
            if manifest_ref and Path(manifest_ref).is_file()
            else []
        )
        container_name = next(
            (
                str(container["name"])
                for workload in workload_roles(documents)
                for container in workload["pod"].get("containers", [])
                if is_model_server_container(container) and container.get("name")
            ),
            "vllm",
        )

        async def capture(command):
            status, stdout, stderr = await self._runner(command)
            return (stdout if status == 0 else stderr).strip()

        return {
            "namespace": namespace,
            "pods": await capture(["kubectl", "get", "pods", "--namespace", namespace, "-o", "wide"]),
            "events": await capture(["kubectl", "get", "events", "--namespace", namespace, "--sort-by=.lastTimestamp"]),
            "decode_modelserver_logs": await capture(
                [
                    "kubectl",
                    "logs",
                    "--namespace",
                    namespace,
                    "-l",
                    "llm-d.ai/role=decode",
                    "-c",
                    container_name,
                    "--tail=120",
                    "--prefix=true",
                ]
            ),
            "prefill_modelserver_logs": await capture(
                [
                    "kubectl",
                    "logs",
                    "--namespace",
                    namespace,
                    "-l",
                    "llm-d.ai/role=prefill",
                    "-c",
                    container_name,
                    "--tail=120",
                    "--prefix=true",
                ]
            ),
            **{
                key: value
                for key, value in execution.items()
                if key.startswith("router_effective_") or key.startswith("router_rendered_")
            },
            "captured_at": datetime.now(UTC).isoformat(),
        }

    async def stop(self, execution, artifact):
        namespace = execution["namespace"]
        resources = self._workload_resources(artifact)
        if not resources:
            names = await self._readiness_deployments({**execution, "_artifact": artifact})
            resources = [("Deployment", name) for name in names]
        outputs = []
        for kind, name in resources:
            if kind == "Deployment":
                command = ["kubectl", "scale", f"deployment/{name}", "--namespace", namespace, "--replicas=0"]
            elif kind == "DisaggregatedSet":
                manifest_ref = artifact.manifest_ref
                document = next(
                    (
                        item
                        for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8"))
                        if item.get("kind") == kind and item.get("metadata", {}).get("name") == name
                    ),
                    None,
                )
                roles = (document or {}).get("spec", {}).get("roles") or []
                patch = [
                    {"op": "replace", "path": f"/spec/roles/{index}/spec/replicas", "value": 0}
                    for index, _role in enumerate(roles)
                ]
                command = [
                    "kubectl",
                    "patch",
                    f"disaggregatedset/{name}",
                    "--namespace",
                    namespace,
                    "--type=json",
                    "--patch",
                    json.dumps(patch),
                ]
            else:
                command = ["kubectl", "scale", f"{kind.lower()}/{name}", "--namespace", namespace, "--replicas=0"]
            status, stdout, stderr = await self._runner(command)
            outputs.append(stderr or stdout)
        return {"stopped": True, "output": "\n".join(outputs), "error": None}

    async def rollback(self, execution, artifact):
        return await self.stop(execution, artifact)

    async def cleanup(self, execution, artifact, *, force=False):
        helm = await asyncio.create_subprocess_exec(
            str(self._helm_path),
            "uninstall",
            _RELEASE_NAME,
            "--namespace",
            execution["namespace"],
            env=self._environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await helm.communicate()
        status, stdout, stderr = await self._runner(
            ["kubectl", "delete", "namespace", execution["namespace"], "--ignore-not-found=true"]
        )
        if artifact.manifest_ref:
            shutil.rmtree(Path(artifact.manifest_ref).parent, ignore_errors=True)
        return {"cleaned_up": status == 0, "output": stdout, "error": stderr or None}

    @staticmethod
    def _set_environment(items, name, value):
        return (
            [{"name": name, "value": value} if item.get("name") == name else item for item in items]
            if any(item.get("name") == name for item in items)
            else [*items, {"name": name, "value": value}]
        )


def wide_ep_model_facts(info: Mapping, config: Mapping) -> dict:
    """Summarize the MoE layout and weight size from Hugging Face model API ``info`` and ``config.json``."""
    text = config.get("text_config") or config
    experts = int(text.get("n_routed_experts") or text.get("num_experts") or text.get("num_local_experts") or 0)
    tensors = info.get("safetensors") or {}
    parameters = tensors.get("parameters") or {}
    total = int(tensors.get("total") or sum(int(count) for count in parameters.values()) or 0)
    weight_bytes = sum(
        int(count) * _DTYPE_BYTES.get(str(dtype).upper(), 1 if str(dtype).upper().startswith("F8") else 2)
        for dtype, count in parameters.items()
    )
    layers = int(text.get("num_hidden_layers") or 0)
    dense_layers = set(text.get("mlp_only_layers") or [])
    first_moe = int(text.get("first_k_dense_replace") or 0)
    step = int(text.get("decoder_sparse_step") or 1)
    moe_layers = sum(
        1 for layer in range(layers) if layer >= first_moe and layer not in dense_layers and (layer + 1) % step == 0
    )
    hidden = int(text.get("hidden_size") or 0)
    intermediate = int(text.get("moe_intermediate_size") or text.get("intermediate_size") or 0)
    expert_parameters = moe_layers * experts * 3 * hidden * intermediate
    quantization = config.get("quantization_config") or text.get("quantization_config") or {}
    return {
        "family": text.get("model_type") or config.get("model_type"),
        "experts": experts,
        "attentionHeads": int(text.get("num_attention_heads") or 0) or None,
        "parametersBillions": round(total / 1e9, 2) if total else None,
        "weightGiB": round(weight_bytes / 1024**3, 1) if weight_bytes else None,
        "expertFraction": round(min(0.99, expert_parameters / total), 3) if total and expert_parameters else None,
        "fp8": str(quantization.get("quant_method") or "").lower() == "fp8",
        "source": "Hugging Face model API and config.json",
    }


async def fetch_wide_ep_model_facts(model: str) -> dict | None:
    """Read public Hugging Face metadata for ``model``; ``None`` when it is unavailable."""
    if model in _MODEL_FACTS:
        return _MODEL_FACTS[model]
    if not _HF_MODEL_ID.fullmatch(model):
        return None
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
            response = await client.get(f"https://huggingface.co/api/models/{model}")
            response.raise_for_status()
            info = response.json()
            sha = info.get("sha")
            if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("Model API did not return an immutable revision")
            response = await client.get(f"https://huggingface.co/{model}/resolve/{sha}/config.json")
            response.raise_for_status()
            facts = wide_ep_model_facts(info, response.json())
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as error:
        logger.warning("Wide-EP model metadata lookup failed for %s (%s)", model, type(error).__name__)
        return None
    _MODEL_FACTS[model] = facts
    return facts


def _release(image: str | None) -> tuple[int, ...] | None:
    match = _RELEASE_TAG.search(image or "")
    return tuple(int(part) for part in match.groups()) if match else None


def _trim_rank_ports(target: dict, pointer: str, per_pod: int, replace: Callable, reason: str) -> None:
    ports = target.get("ports")
    if not isinstance(ports, list):
        return
    kept = [
        port
        for port in ports
        if not ((match := _RANK_PORT.search(str(port.get("name") or ""))) and int(match[1]) >= per_pod)
    ]
    replace(target, "ports", kept, pointer + "/ports", reason)


def pack_pods(pods: list[tuple[str, int]], free: Mapping[str, int]) -> dict[str, list[str]] | None:
    """Place ``(key, cards)`` pods best-fit-decreasing into per-node free cards; ``None`` when they do not fit."""
    remaining = dict(free)
    placement: dict[str, list[str]] = {}
    for key, size in sorted(pods, key=lambda pod: -pod[1]):
        node = min(
            (name for name, count in remaining.items() if count >= size),
            key=lambda name: (remaining[name], name),
            default=None,
        )
        if node is None:
            return None
        remaining[node] -= size
        placement.setdefault(key, []).append(node)
    return placement


def wide_ep_pod_demands(documents: list[dict]) -> list[tuple[str, int]]:
    """Return ``(workload, cards)`` for every pod of the data-parallel Wide-EP LeaderWorkerSets in a manifest."""
    from llm_d_lens.deploy.guide_planning import quantity_number
    from llm_d_lens.hardware.resolver import resolve_by_device_class, resolve_by_resource

    templates = {
        (document.get("metadata") or {}).get("name"): document
        for document in documents
        if document.get("kind") == "ResourceClaimTemplate"
    }
    demands = []
    for workload in workload_roles(documents):
        template = workload["spec"].get("leaderWorkerTemplate")
        pod = workload["pod"]
        servers = [container for container in pod.get("containers", []) if is_model_server_container(container)]
        if not isinstance(template, dict) or not any(
            entry.get("name") == "DP_SIZE_LOCAL" for container in servers for entry in container.get("env") or []
        ):
            continue
        cards = sum(
            int(request["exactly"].get("count") or 1)
            for reference in pod.get("resourceClaims") or []
            for request in (
                (
                    ((templates.get(reference.get("resourceClaimTemplateName")) or {}).get("spec") or {}).get("spec")
                    or {}
                ).get("devices")
                or {}
            ).get("requests")
            or []
            if request.get("exactly") and resolve_by_device_class(request["exactly"].get("deviceClassName", ""))
        ) + sum(
            int(quantity_number(value))
            for container in pod.get("containers", [])
            for key, value in ((container.get("resources") or {}).get("limits") or {}).items()
            if resolve_by_resource(key)
        )
        pods = int(template.get("size") or 1) * int(workload["spec"].get("replicas") or 1)
        demands += [(str(workload["name"]), cards)] * pods if cards else []
    return demands


def plan_wide_ep_topology(
    workloads: list[dict],
    *,
    documents: list[dict],
    claim_counts: dict,
    model: str,
    facts: dict | None,
    profile,
    accelerator_model: str,
    accelerator_memory: float,
    available: int,
    nodes: list[dict] | None = None,
    resource_basis: str = "available",
    image: str | None,
    requested: Mapping,
    replace: Callable,
    errors: list[str],
    warnings: list[str],
) -> dict | None:
    """Size each data-parallel Wide-EP role for the model and hardware, patching the workloads in place.

    Only roles whose model server declares ``DP_SIZE_LOCAL`` under a ``leaderWorkerTemplate`` are
    scalable; other variants keep their fixed upstream topology. A role with one rank per pod and a
    ``TP_SIZE`` (Intel XPU) varies its tensor parallel size; other roles vary their ranks per pod.
    ``nodes`` lists ``{"name", "capacity", "free"}`` accelerator counts of the requested profile; all
    roles' pods are packed jointly into them. Without nodes only the aggregate ``available`` count is
    checked. Returns the planned topology, or ``None`` when nothing was planned.
    """
    from llm_d_lens.deploy.guide_planning import estimate_model, quantity_number, resource_role
    from llm_d_lens.hardware.resolver import resolve_by_device_class, resolve_by_resource

    templates = {
        (document.get("metadata") or {}).get("name"): (index, document)
        for index, document in enumerate(documents)
        if document.get("kind") == "ResourceClaimTemplate"
    }
    roles = []
    for workload in workloads:
        template = workload["spec"].get("leaderWorkerTemplate")
        found = next(
            (
                (index, container)
                for index, container in enumerate(workload["pod"].get("containers", []))
                if is_model_server_container(container)
            ),
            None,
        )
        if not isinstance(template, dict) or found is None:
            continue
        environment = {entry.get("name"): str(entry.get("value", "")) for entry in found[1].get("env") or []}
        if not environment.get("DP_SIZE_LOCAL", "").isdecimal():
            continue
        claim_requests = []
        for reference in workload["pod"].get("resourceClaims") or []:
            index, document = templates.get(reference.get("resourceClaimTemplateName"), (None, None))
            if document is None:
                continue
            requests = (((document.get("spec") or {}).get("spec") or {}).get("devices") or {}).get("requests") or []
            claim_requests += [
                (document, request["exactly"], f"/documents/{index}/spec/spec/devices/requests/{position}/exactly")
                for position, request in enumerate(requests)
                if request.get("exactly") and resolve_by_device_class(request["exactly"].get("deviceClassName", ""))
            ]
        roles.append(
            {
                "workload": workload,
                "index": found[0],
                "container": found[1],
                "environment": environment,
                "claims": claim_requests,
                "local": int(environment["DP_SIZE_LOCAL"]),
                "tp": int(environment["TP_SIZE"]) if environment.get("TP_SIZE", "").isdecimal() else 1,
                "size": int(template.get("size") or 1),
                "replicas": int(workload["spec"].get("replicas") or 1),
            }
        )
    if not roles:
        return None
    if facts and not facts.get("experts"):
        errors.append(
            f"{model} is a dense model without routed experts; Wide-EP shards MoE experts across ranks and "
            "cannot serve it. Choose Optimized Baseline or P/D Disaggregation instead."
        )
        return None
    weight = (facts or {}).get("weightGiB")
    fraction = (facts or {}).get("expertFraction")
    basis = "model-config"
    if not weight or not fraction:
        billions = (facts or {}).get("parametersBillions") or estimate_model(model)["parametersBillions"]
        if not billions:
            warnings.append(
                f"Wide-EP could not read the size or expert layout of {model}; the upstream topology is kept. "
                "Confirm it is a Mixture-of-Experts model that fits before deploying."
            )
            return None
        weight, fraction, basis = round(billions * 1e9 * 2 / 1024**3, 1), 0.9, "estimate"
        warnings.append(
            f"Hugging Face metadata for {model} was unavailable; Wide-EP was sized from an estimate of {weight} GiB "
            "BF16 weights with 90% in experts. Confirm it is a Mixture-of-Experts model."
        )
    if not accelerator_memory:
        warnings.append("Accelerator memory is unknown; the upstream Wide-EP topology is kept unchanged.")
        return None
    experts = (facts or {}).get("experts") or 0
    budget = accelerator_memory * _WEIGHT_BUDGET

    def per_card(ranks: int, tp: int) -> float:
        return weight * (1 - fraction) / tp + weight * fraction / (ranks * tp)

    def uneven(ranks: int) -> bool:
        # Unknown expert counts are assumed to be powers of two.
        return bool(experts % ranks if experts else ranks & (ranks - 1))

    heads = (facts or {}).get("attentionHeads")
    inventory = [node for node in nodes or [] if node.get("capacity")]
    total_basis = resource_basis == "total"
    bins = {
        node["name"]: int(node["capacity"] if total_basis or node.get("free") is None else node["free"])
        for node in inventory
    }
    largest = max((int(node["capacity"]) for node in inventory), default=0)
    if not total_basis and any(node.get("free") is None for node in inventory):
        warnings.append(
            "Could not read accelerator allocations (Pods or ResourceClaims); Wide-EP placement assumes every "
            "accelerator on each node is free."
        )
    objective = requested.get("wideEpObjective") or WIDE_EP_OBJECTIVES[0]
    if objective not in WIDE_EP_OBJECTIVES:
        errors.append(f"wideEpObjective must be one of {', '.join(WIDE_EP_OBJECTIVES)}.")
        return None

    def requested_count(key: str, minimum: int, label: str) -> int | None:
        raw = requested.get(key)
        if raw in (None, ""):
            return None
        value = int(raw) if not isinstance(raw, bool) and str(raw).isdecimal() else 0
        if value < minimum:
            errors.append(f"{label} must be a whole number of at least {minimum}.")
            return 0
        return value

    options, wanted, failed = {}, {}, False
    for item in roles:
        role, source_tp, local = item["workload"]["role"], item["tp"], item["local"]
        label = f"{role.capitalize()} Wide-EP"
        want = {
            "ranks": requested_count(f"{role}DataParallelSize", 2, f"{label} ranks"),
            "tp": requested_count(f"{role}WideEpTensorParallelSize", 1, f"{label} TP"),
            "perPod": requested_count(f"{role}WideEpRanksPerPod", 1, f"{label} ranks per pod"),
            "replicas": requested_count(f"{role}WideEpReplicas", 1, f"{label} replicas"),
        }
        wanted[role] = want
        if 0 in want.values():
            failed = True
            continue
        split = len(item["claims"]) or 1
        limit = largest or local * source_tp
        # One rank per pod with an explicit TP_SIZE (Intel XPU) varies TP; other layouts vary ranks per pod.
        flexible_tp = local == 1 and "TP_SIZE" in item["environment"]
        tps = (
            [tp for tp in _TP_CHOICES if tp <= limit and tp % split == 0 and (not heads or heads % tp == 0)]
            if flexible_tp
            else [source_tp]
        )
        if want["tp"] and want["tp"] not in tps:
            errors.append(
                f"{label} TP={want['tp']} is not supported: "
                + (
                    f"it must be a power of two that divides the {heads or 'model'} attention heads, splits evenly "
                    f"across {split} claim group(s) and fits a {limit}-accelerator node."
                    if flexible_tp
                    else f"this Guide fixes TP at {source_tp} per rank."
                )
            )
            failed = True
            continue
        if want["perPod"] and want["perPod"] > local:
            errors.append(f"{label} ranks per pod must be at most {local}, the rank ports the Guide defines.")
            failed = True
            continue
        replicas = want["replicas"] or item["replicas"]
        found = []
        for tp in [want["tp"]] if want["tp"] else tps:
            for per_pod in [want["perPod"]] if want["perPod"] else range(1, local + 1):
                if per_pod * tp > limit or (want["ranks"] and want["ranks"] % per_pod):
                    continue
                counts = [want["ranks"] // per_pod] if want["ranks"] else range(math.ceil(2 / per_pod), _MAX_PODS + 1)
                fitting = [pods for pods in counts if want["ranks"] or per_card(per_pod * pods, tp) <= budget]
                even = next((pods for pods in fitting if not uneven(per_pod * pods)), None)
                for pods in dict.fromkeys(pods for pods in (*fitting[:1], even) if pods):
                    ranks = per_pod * pods
                    found.append(
                        {
                            "tp": tp,
                            "perPod": per_pod,
                            "pods": pods,
                            "replicas": replicas,
                            "ranks": ranks,
                            "cards": ranks * tp * replicas,
                            "tight": per_card(ranks, tp) > budget,
                            "uneven": uneven(ranks),
                            "distance": abs(tp - source_tp),
                        }
                    )
        if not found:
            errors.append(
                f"No {role} Wide-EP layout fits {weight} GiB of weights on {accelerator_memory:g} GiB cards "
                f"within {limit}-accelerator nodes"
                + (" with the requested TP, ranks and ranks per pod." if any(want.values()) else ".")
            )
            failed = True
            continue
        options[role] = sorted(
            found,
            key=lambda option: (option["tight"], option["uneven"], option["cards"], option["pods"], option["distance"]),
        )
    if failed:
        return None

    def pods_of(combo: tuple[dict, ...]) -> list[tuple[str, int]]:
        return [
            (role, option["perPod"] * option["tp"])
            for role, option in zip(options, combo, strict=True)
            for _ in range(option["pods"] * option["replicas"])
        ]

    def place(combo: tuple[dict, ...]) -> dict[str, list[str]] | None:
        if not bins:
            fits = not available or sum(option["cards"] for option in combo) <= available
            return {} if fits else None
        return pack_pods(pods_of(combo), bins)

    combos = sorted(
        itertools.product(*options.values()),
        key=lambda combo: tuple(
            sum(option[key] for option in combo) for key in ("tight", "uneven", "cards", "pods", "distance")
        ),
    )
    chosen, placement = next(
        ((combo, found) for combo in combos if (found := place(combo)) is not None), (combos[0], None)
    )
    if placement is None:
        need = " + ".join(
            f"{role} {option['pods'] * option['replicas']}×{option['perPod'] * option['tp']}"
            for role, option in zip(options, chosen, strict=True)
        )
        if bins:
            nodes_text = ", ".join(f"{name} {count}" for name, count in bins.items())
            errors.append(
                f"Wide-EP cannot place {model}: the smallest layout needs pods of {need} accelerators "
                f"({sum(option['cards'] for option in chosen)} in total), but the {resource_basis} accelerators "
                f"per node are {nodes_text}. Free accelerators on fewer nodes, set a smaller TP or ranks per pod, "
                "or plan on total capacity."
            )
        else:
            errors.append(
                f"Wide-EP needs {sum(option['cards'] for option in chosen)} accelerators ({need} per pod) but only "
                f"{available} are available; lower the per-role ranks or free accelerators."
            )
    elif objective == "kv-headroom":
        # Grow each role's pods toward the Guide's card count while the joint placement still fits.
        caps = {
            item["workload"]["role"]: item["size"] * item["local"] * item["tp"] * item["replicas"] for item in roles
        }
        grown = True
        while grown:
            grown = False
            for index, role in enumerate(options):
                option = chosen[index]
                if wanted[role]["ranks"]:
                    continue
                pods = option["pods"] + 1
                ranks = option["perPod"] * pods
                larger = {
                    **option,
                    "pods": pods,
                    "ranks": ranks,
                    "cards": ranks * option["tp"] * option["replicas"],
                    "tight": per_card(ranks, option["tp"]) > budget,
                    "uneven": uneven(ranks),
                }
                if pods > _MAX_PODS or larger["cards"] > max(caps[role], option["cards"]):
                    continue
                candidate = (*chosen[:index], larger, *chosen[index + 1 :])
                if (found := place(candidate)) is not None:
                    chosen, placement, grown = candidate, found, True
    if bins and total_basis and placement is not None and all(node.get("free") is not None for node in inventory):
        free = {node["name"]: int(node["free"]) for node in inventory}
        if pack_pods(pods_of(chosen), free) is None:
            warnings.append(
                "The Wide-EP layout is planned on total capacity and does not fit the accelerators free now; "
                "its pods stay Pending until enough accelerators are released."
            )
    plans = {}
    for item, option in zip(roles, chosen, strict=True):
        role, source_tp = item["workload"]["role"], item["tp"]
        label = f"{role.capitalize()} Wide-EP"
        ranks, tp = option["ranks"], option["tp"]
        recommended = next(
            (
                count
                for count in range(2, _MAX_PODS * option["perPod"] + 1)
                if per_card(count, tp) <= budget and not uneven(count)
            ),
            ranks,
        )
        if option["tight"]:
            warnings.append(
                f"{label} ranks={ranks} is below the recommended {recommended}: each card holds about "
                f"{per_card(ranks, tp):.1f} GiB of weights on {accelerator_memory:g} GiB, leaving little KV cache "
                "memory; startup may fail."
            )
        if tp != source_tp:
            warnings.append(
                f"{label} uses TP{tp} per rank instead of the Guide's TP{source_tp} to fit {model} on the "
                "selected accelerators; this topology is not validated by the upstream Guide."
            )
        if experts and option["uneven"]:
            warnings.append(
                f"{label} uses {ranks} ranks, which does not divide the model's {experts} experts; "
                "vLLM places uneven expert counts on the ranks."
            )
        nodes_used = (placement or {}).get(role, [])
        plans[role] = {
            "ranks": ranks,
            "ranksPerPod": option["perPod"],
            "pods": option["pods"],
            "tensorParallelSize": tp,
            "replicas": option["replicas"],
            "accelerators": option["cards"],
            "recommendedRanks": recommended if option["tight"] else ranks,
            "weightGiBPerCard": round(per_card(ranks, tp), 1),
            "placement": nodes_used or None,
            "crossNode": len(set(nodes_used)) > 1 if nodes_used else None,
        }

    patterns = profile.planning.wide_ep_kernel_models if profile else ()
    capable = (
        any(re.search(pattern, accelerator_model, re.IGNORECASE) for pattern in patterns) if accelerator_model else None
    )
    model_env = {
        key: str(value)
        for rule in (profile.planning.wide_ep_environment if profile and accelerator_model else ())
        if rule.get("pattern") and re.search(rule["pattern"], accelerator_model, re.IGNORECASE)
        for key, value in (rule.get("env") or {}).items()
    }
    fp8 = (facts or {}).get("fp8")
    deepseek = re.search(r"deepseek", f"{(facts or {}).get('family') or ''} {model}", re.IGNORECASE)
    all2all = stale_image = None
    changed: set[str] = set()
    kernel_flags = False
    for item in roles:
        plan = plans.get(item["workload"]["role"])
        if not plan:
            continue
        workload, container = item["workload"], item["container"]
        pointer = f"{workload['pod_pointer']}/containers/{item['index']}"
        reason = (
            f"size Wide-EP {workload['role']} to {plan['ranks']} rank(s) for {model} on "
            f"{accelerator_model or 'the selected accelerators'}"
        )
        source_image = container.get("image")
        replace(
            workload["spec"]["leaderWorkerTemplate"],
            "size",
            plan["pods"],
            workload["spec_pointer"] + "/leaderWorkerTemplate/size",
            reason,
        )
        if plan["replicas"] != item["replicas"]:
            replace(workload["spec"], "replicas", plan["replicas"], workload["replicas_pointer"], reason)
        devices = plan["ranksPerPod"] * plan["tensorParallelSize"]
        sizes = {"DP_SIZE_LOCAL": plan["ranksPerPod"], "TP_SIZE": plan["tensorParallelSize"], "CCL_LOCAL_SIZE": devices}
        edited = deepcopy(container)
        edited["env"] = [
            {**entry, "value": str(sizes[entry["name"]])} if entry.get("name") in sizes else entry
            for entry in edited.get("env") or []
        ]
        for document, request, location in item["claims"]:
            count = devices // len(item["claims"])
            if request.get("count") != count:
                replace(request, "count", count, location + "/count", reason)
            claim_counts[resource_role(document)] = devices
        ratio = devices / (item["local"] * item["tp"])
        resources = deepcopy(container.get("resources") or {})
        for group in ("limits", "requests"):
            values = resources.get(group) or {}
            for key, value in list(values.items()):
                if resolve_by_resource(key):
                    values[key] = str(plan["ranksPerPod"] * plan["tensorParallelSize"])
                elif ratio != 1 and key == "cpu":
                    values[key] = max(1, math.ceil(quantity_number(value) * ratio))
                elif (
                    ratio != 1
                    and key in {"memory", "ephemeral-storage"}
                    and re.fullmatch(r"\d+(?:\.\d+)?[KMGT]i", str(value))
                ):
                    values[key] = f"{max(1, math.ceil(quantity_number(value) * ratio))}Gi"
        if resources:
            replace(container, "resources", resources, pointer + "/resources", reason)
        _trim_rank_ports(container, pointer, plan["ranksPerPod"], replace, reason)
        for index, init in enumerate(workload["pod"].get("initContainers", [])):
            if init.get("name") != "routing-proxy":
                continue
            location = f"{workload['pod_pointer']}/initContainers/{index}"
            _trim_rank_ports(init, location, plan["ranksPerPod"], replace, reason)
            if isinstance(init.get("args"), list):
                replace(
                    init,
                    "args",
                    [
                        f"--data-parallel-size={plan['ranksPerPod']}"
                        if str(arg).startswith("--data-parallel-size=")
                        else arg
                        for arg in init["args"]
                    ],
                    location + "/args",
                    reason,
                )
        backend = str(runtime_argument(edited, "all2all-backend") or "")
        uses_deep_gemm = runtime_argument(edited, "moe-backend") == "deep_gemm"
        kernel_flags |= backend.startswith("deepep") or uses_deep_gemm
        if capable is False and backend.startswith("deepep"):
            apply_runtime_overrides(
                edited, [{"kind": "argument", "name": "all2all-backend", "value": "allgather_reducescatter"}]
            )
            changed.add("all2all")
        if uses_deep_gemm and (capable is False or (facts is not None and not fp8)):
            remove_runtime_argument(edited, "moe-backend")
            edited["env"] = [entry for entry in edited["env"] if entry.get("name") != "VLLM_USE_DEEP_GEMM"]
            changed.add("deep_gemm")
        if model_env:
            existing_env = {entry.get("name") for entry in edited.get("env") or []}
            apply_runtime_overrides(
                edited,
                [
                    {"kind": "environment", "name": name, "value": value}
                    for name, value in model_env.items()
                    if name not in existing_env
                ],
            )
        removed = [] if deepseek else [remove_runtime_argument(edited, name) for name in _DEEPSEEK_TOOLING_ARGUMENTS]
        if any(removed):
            changed.add("tooling")
        all2all = runtime_argument(edited, "all2all-backend") or all2all
        for key in ("command", "args", "env"):
            if key in edited and (key in container or edited[key]):
                replace(container, key, edited[key], f"{pointer}/{key}", reason)
        source_release, target_release = _release(source_image), _release(image)
        if source_release and target_release and target_release < source_release:
            stale_image = stale_image or source_image

    if stale_image:
        # An explicit user image is respected; a default Lens could not replace is blocked.
        (warnings if requested.get("runtimeImageOverride") else errors).append(
            f"Runtime image {image} is older than the Guide's {stale_image}; Wide-EP flags such as "
            "--data-parallel-supervisor-port, --moe-backend and --all2all-backend may be unsupported."
        )
    if "all2all" in changed:
        warnings.append(
            f"{accelerator_model} does not support the DeepEP/DeepGEMM kernels used upstream; Wide-EP uses "
            "--all2all-backend allgather_reducescatter and vLLM's default MoE kernels instead. "
            "Throughput is lower than the upstream reference."
        )
    elif "deep_gemm" in changed:
        warnings.append(
            f"{model} has no FP8 block-quantized weights for {accelerator_model}; the DeepGEMM MoE backend was removed."
        )
    if capable is None and kernel_flags:
        warnings.append("The accelerator model is unknown; the upstream DeepEP/DeepGEMM kernels are kept unverified.")
    if "tooling" in changed:
        warnings.append(f"Removed the upstream DeepSeek-R1 tool-calling arguments that do not apply to {model}.")
    if any(plan["pods"] > 1 for plan in plans.values()):
        warnings.append(
            "Wide-EP ranks span several pods; cross-pod expert traffic needs RDMA (InfiniBand/RoCE) between "
            "nodes, which Lens does not verify."
        )
    per_pod = sorted({plan["ranksPerPod"] for plan in plans.values()})
    if len(per_pod) > 1:
        warnings.append(
            f"Prefill and decode use different ranks per pod ({', '.join(map(str, per_pod))}); the router targets "
            f"the first {per_pod[0]} rank port(s) of each pod."
        )
    return {
        "roles": plans,
        "routerTargetPorts": list(range(8000, 8000 + per_pod[0])) if per_pod else [],
        "experts": experts or None,
        "weightGiB": weight,
        "expertFraction": fraction,
        "basis": basis,
        "acceleratorModel": accelerator_model or None,
        "acceleratorMemoryGiB": accelerator_memory,
        "kernelsSupported": capable,
        "all2allBackend": all2all,
        "objective": objective,
        "nodes": bins or None,
    }
