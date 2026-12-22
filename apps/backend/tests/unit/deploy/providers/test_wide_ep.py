"""Tests for the structured wide expert-parallelism (wide-ep) deployment adapter."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from llm_d_lens.deploy.providers.guide_adapter import GuideDefinition, GuideDeploymentArtifact
from llm_d_lens.deploy.providers.wide_ep import WideEpAdapter

_MODEL_MOUNT = {
    "storageVolumeId": "cache-volume",
    "volumeSource": {"nfs": {"server": "nfs.example.com", "path": "/exports"}},
    "readOnly": False,
}


def _adapter(tmp_path: Path, *, accelerator: str = "gpu", sources: dict | None = None) -> WideEpAdapter:
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._definition = GuideDefinition("wide-ep", "source", "content", "supported-core")
    adapter._sources = sources if sources is not None else {"base": tmp_path}
    adapter._root = tmp_path
    adapter._environment = None
    adapter._accelerator = accelerator
    adapter._guide_root = tmp_path
    return adapter


def test_discover_reports_the_validated_accelerator_for_this_run(tmp_path):
    import llm_d_lens.deploy.providers.wide_ep as wide_ep

    monkeypatch_sources = {"base": tmp_path}
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._accelerator = "xpu"
    adapter._sources = monkeypatch_sources
    adapter._definition = GuideDefinition(
        "wide-ep",
        "local-wide-ep",
        "hash",
        "supported-core",
        {
            "variants": sorted(monkeypatch_sources),
            "default_variant": "base",
            "accelerators": [key for key in wide_ep._VALIDATED_ACCELERATORS if key == adapter._accelerator],
            "structured_custom_parameters": True,
        },
    )
    definition = adapter.discover()
    assert definition.capabilities["accelerators"] == ["xpu"]
    assert definition.capabilities["default_variant"] == "base"


def test_validate_inputs_rejects_amd_naturally_when_no_overlay_is_discovered(tmp_path):
    # amd is upstream-validated but Lens has no registered hardware profile for it yet, so
    # guide_overlays() finds no Kustomize entry points; this must fail the same generic way
    # as any other guide missing its accelerator overlay, not via a hardcoded amd rejection.
    adapter = _adapter(tmp_path, accelerator="amd", sources={})
    result = adapter.validate_inputs(adapter._definition, {}, {"model": {"name": "m"}, "runtime": {"image": "r:v1"}})
    assert result.accepted is False
    assert "registered hardware profile" not in result.reasons[0]


def test_validate_inputs_requires_model_name():
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._accelerator = "gpu"
    adapter._sources = {"base": Path(".")}
    result = adapter.validate_inputs(None, {}, {"runtime": {"image": "r:v1"}})
    assert result.accepted is False
    assert "model.name" in result.reasons[0]


@pytest.mark.asyncio
async def test_render_patches_model_image_and_env_for_every_rendered_role(tmp_path):
    import llm_d_lens.deploy.providers.wide_ep as wide_ep

    documents = [
        {
            "kind": "Deployment",
            "metadata": {"name": f"wide-ep-vllm-{role}"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "modelserver", "args": ["old-model", "--max-model-len=32000"], "env": []}
                        ]
                    }
                }
            },
        }
        for role in ("prefill", "decode")
    ]
    process = Mock(returncode=0)
    process.communicate = AsyncMock(return_value=(yaml.safe_dump_all(documents).encode(), b""))
    monkeypatch_exec = AsyncMock(return_value=process)
    import asyncio as real_asyncio

    original_exec = real_asyncio.create_subprocess_exec
    real_asyncio.create_subprocess_exec = monkeypatch_exec
    wide_ep.resolve_mount = AsyncMock(return_value=None)
    try:
        adapter = _adapter(tmp_path)
        overrides = {
            "model": {"name": "deepseek-ai/DeepSeek-V2-Lite-Chat"},
            "runtime": {"image": "example/vllm:latest"},
        }
        artifact = await adapter.render(adapter._definition, overrides)
    finally:
        real_asyncio.create_subprocess_exec = original_exec

    rendered = list(yaml.safe_load_all(Path(artifact.manifest_ref).read_text(encoding="utf-8")))
    for document in rendered:
        container = document["spec"]["template"]["spec"]["containers"][0]
        assert container["args"][0] == "deepseek-ai/DeepSeek-V2-Lite-Chat"
        assert container["image"] == "example/vllm:latest"
    assert sorted(artifact.deployment_contract["readinessDeployments"]) == [
        "wide-ep-vllm-decode",
        "wide-ep-vllm-prefill",
    ]


class _ReadinessRunner:
    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    async def __call__(self, command: list[str]) -> tuple[int, str, str]:
        self.commands.append(command)
        if command[1:3] == ["get", "service"]:
            return (
                0,
                json.dumps(
                    {
                        "items": [
                            {"metadata": {"name": "wide-ep-epp"}, "spec": {"ports": [{"name": "http", "port": 80}]}}
                        ]
                    }
                ),
                "",
            )
        return 0, "deployment successfully rolled out", ""


@pytest.mark.asyncio
async def test_readiness_discovers_the_epp_endpoint():
    adapter = _adapter(Path("."), accelerator="gpu")
    adapter._runner = _ReadinessRunner()
    adapter._timeout = 30
    execution = {
        "namespace": "llmd-test",
        "_artifact": GuideDeploymentArtifact(
            "wide-ep", "hash", deployment_contract={"readinessDeployments": ["wide-ep-prefill", "wide-ep-decode"]}
        ),
    }
    result = await adapter.readiness(execution)
    assert result.accepted is True
    assert execution["endpoint_url"] == "http://wide-ep-epp.llmd-test.svc:80"


@pytest.mark.asyncio
async def test_stop_patches_disaggregatedset_role_replicas(tmp_path):
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "kind": "DisaggregatedSet",
                "metadata": {"name": "wide-ep"},
                "spec": {
                    "roles": [
                        {"name": "prefill", "spec": {"replicas": 16}},
                        {"name": "decode", "spec": {"replicas": 16}},
                    ]
                },
            }
        )
    )
    adapter = _adapter(tmp_path, accelerator="gpu")
    runner = _ReadinessRunner()
    adapter._runner = runner
    artifact = GuideDeploymentArtifact(
        "wide-ep", "hash", manifest_ref=str(manifest), deployment_contract={"readinessDeployments": []}
    )

    def monkeypatch_resources(_artifact):
        return [("DisaggregatedSet", "wide-ep")]

    adapter._workload_resources = staticmethod(monkeypatch_resources)
    result = await adapter.stop({"namespace": "llmd-test"}, artifact)
    assert result["stopped"] is True
    patch_command = next(command for command in runner.commands if command[1] == "patch")
    patch = json.loads(patch_command[-1])
    assert patch == [
        {"op": "replace", "path": "/spec/roles/0/spec/replicas", "value": 0},
        {"op": "replace", "path": "/spec/roles/1/spec/replicas", "value": 0},
    ]


def test_wide_ep_planning_and_manifest_facts_support_nvidia_disaggregated_set_and_xpu_lws():
    from llm_d_lens.configuration.manifest_facts import validate_manifest_facts
    from llm_d_lens.deploy.guide_planning import plan_documents
    from llm_d_lens.infrastructure import yaml_dumps_all

    def nvidia_role(name: str, port: int, kv_role: str) -> dict:
        return {
            "name": name,
            "metadata": {"labels": {"llm-d.ai/guide": "wide-ep", "llm-d.ai/role": name}},
            "spec": {
                "replicas": 1,
                "leaderWorkerTemplate": {
                    "size": 2,
                    "workerTemplate": {
                        "metadata": {"labels": {"llm-d.ai/guide": "wide-ep", "llm-d.ai/role": name}},
                        "spec": {
                            "containers": [
                                {
                                    "name": "vllm",
                                    "image": "ghcr.io/llm-d/vllm:v1",
                                    "command": ["/bin/bash", "-c"],
                                    "args": [
                                        "find /dev/shm -type f -delete\n"
                                        "START_RANK=$(( ${LWS_WORKER_INDEX:-0} * DP_SIZE_LOCAL ))\n"
                                        f"exec vllm serve deepseek-ai/DeepSeek-R1-0528 --port {port} "
                                        "--enable-expert-parallel --tensor-parallel-size $TP_SIZE "
                                        "--data-parallel-size $((LWS_GROUP_SIZE * DP_SIZE_LOCAL)) "
                                        "--data-parallel-size-local $DP_SIZE_LOCAL "
                                        "--data-parallel-address ${LWS_LEADER_ADDRESS} "
                                        "--data-parallel-start-rank $START_RANK "
                                        f'--kv_transfer_config \'{{"kv_connector":"NixlConnector","kv_role":"{kv_role}"}}\''
                                    ],
                                    "env": [
                                        {"name": "DP_SIZE_LOCAL", "value": "8"},
                                        {"name": "TP_SIZE", "value": "1"},
                                    ],
                                    "resources": {
                                        "limits": {"nvidia.com/gpu": "8", "memory": "64Gi"},
                                        "requests": {"cpu": "16", "nvidia.com/gpu": "8", "memory": "64Gi"},
                                    },
                                }
                            ]
                        },
                    },
                },
            },
        }

    nvidia_docs = [
        {
            "apiVersion": "disaggregatedset.x-k8s.io/v1",
            "kind": "DisaggregatedSet",
            "metadata": {"name": "wide-ep-nvidia-gpu-vllm"},
            "spec": {
                "roles": [
                    nvidia_role("prefill", 8000, "kv_producer"),
                    nvidia_role("decode", 8200, "kv_consumer"),
                ]
            },
        }
    ]
    machine = {"cpu": {"logicalCores": 256}, "memoryGiB": 4096, "accelerator": {"count": 32, "memoryGiB": 141}}
    cluster = {
        "preflightPassed": True,
        "allocatable": {"cpu": 256, "memoryGiB": 4096},
        "accelerator": {"count": 32, "memoryGiB": 141},
        "deviceClasses": ["gpu.intel.com", "dranet-rdma"],
    }
    planned_gpu = plan_documents(
        nvidia_docs,
        "Qwen/Qwen3-235B-A22B",
        machine,
        cluster,
        {
            "guide": "wide-ep",
            "accelerator": "gpu",
            "modelServer": "vllm",
            "resourceBasis": "total",
            "recommendationGpuCount": 32,
            "runtimeImage": "ghcr.io/llm-d/vllm:v1",
            "runtimeImageOverride": True,
            "modelSource": "auto-cache",
            "_modelMount": _MODEL_MOUNT,
        },
    )
    assert planned_gpu["validation"]["errors"] == []
    assert planned_gpu["summary"]["plannedReplicasByRole"] == {"prefill": 1, "decode": 1}
    assert planned_gpu["summary"]["tensorParallelSizeByRole"] == {"prefill": 1, "decode": 1}
    assert planned_gpu["summary"]["dataParallelSizeByRole"] == {"prefill": 16, "decode": 16}
    assert planned_gpu["summary"]["requestedAccelerators"] == 32
    validate_manifest_facts(
        {
            "deploymentType": "pd",
            "model": {"name": "Qwen/Qwen3-235B-A22B"},
            "serving": {"replicaCount": 1, "tensorParallelSize": 1},
            "prefill": {"replicaCount": 1, "tensorParallelSize": 1},
            "decode": {"replicaCount": 1, "tensorParallelSize": 1},
            "estimateConfiguration": {
                "model": {"name": "Qwen/Qwen3-235B-A22B"},
                "hardware": {"profile_id": "nvidia", "model": "H200", "nodes": 4, "devices_per_node": 8},
                "configuration": {
                    "mode": "disagg",
                    "engine": "vllm",
                    "roles": [
                        {"role": "prefill", "tp": 1, "pp": 1, "dp": 16, "replicas": 1, "expert_parallel": True},
                        {"role": "decode", "tp": 1, "pp": 1, "dp": 16, "replicas": 1, "expert_parallel": True},
                    ],
                },
            },
            "runtime": {
                "image": "ghcr.io/llm-d/vllm:v1",
                "modelServer": "vllm",
                "modelSource": "auto-cache",
                "storageVolumeId": _MODEL_MOUNT["storageVolumeId"],
            },
            "officialGuide": {"source": {"guide": "wide-ep", "commit": "a" * 40}},
        },
        yaml_dumps_all(planned_gpu["documents"], sort_keys=False),
    )

    xpu_docs = [
        {
            "apiVersion": "leaderworkerset.x-k8s.io/v1",
            "kind": "LeaderWorkerSet",
            "metadata": {"name": "wide-ep-xpu", "labels": {"llm-d.ai/role": "decode"}},
            "spec": {
                "replicas": 1,
                "leaderWorkerTemplate": {
                    "size": 2,
                    "workerTemplate": {
                        "metadata": {"labels": {"llm-d.ai/guide": "wide-ep", "llm-d.ai/role": "decode"}},
                        "spec": {
                            "resourceClaims": [{"name": "claim", "resourceClaimTemplateName": "xpu-claim"}],
                            "containers": [
                                {
                                    "name": "vllm",
                                    "image": "ghcr.io/llm-d/xpu-vllm:v1",
                                    "command": ["/bin/bash", "-euo", "pipefail", "-c"],
                                    "args": [
                                        'hostname "deepseek-${LWS_WORKER_INDEX:-0}"\n'
                                        "find /dev/shm -type f -delete\n"
                                        "exec vllm serve deepseek-ai/DeepSeek-V2-Lite-Chat "
                                        "--tensor-parallel-size ${TP_SIZE} --enable-expert-parallel"
                                    ],
                                    "env": [{"name": "TP_SIZE", "value": "2"}],
                                    "resources": {
                                        "limits": {"cpu": "16", "memory": "64Gi"},
                                        "claims": [{"name": "claim"}],
                                    },
                                }
                            ],
                        },
                    },
                },
            },
        },
        {
            "apiVersion": "resource.k8s.io/v1",
            "kind": "ResourceClaimTemplate",
            "metadata": {"name": "xpu-claim"},
            "spec": {
                "spec": {
                    "devices": {
                        "requests": [{"name": "intel", "exactly": {"deviceClassName": "gpu.intel.com", "count": 2}}]
                    }
                }
            },
        },
    ]
    planned_xpu = plan_documents(
        xpu_docs,
        "deepseek-ai/DeepSeek-V2-Lite-Chat",
        machine,
        cluster,
        {
            "guide": "wide-ep",
            "accelerator": "xpu",
            "modelServer": "vllm",
            "resourceBasis": "total",
            "recommendationGpuCount": 32,
            "runtimeImage": "ghcr.io/llm-d/xpu-vllm:v1",
            "runtimeImageOverride": True,
            "modelSource": "auto-cache",
            "_modelMount": _MODEL_MOUNT,
        },
    )
    assert planned_xpu["validation"]["errors"] == []
    assert planned_xpu["summary"]["plannedReplicasByRole"] == {"decode": 1}
    assert planned_xpu["summary"]["tensorParallelSizeByRole"] == {"decode": 2}
    validate_manifest_facts(
        {
            "deploymentType": "baseline",
            "model": {"name": "deepseek-ai/DeepSeek-V2-Lite-Chat"},
            "serving": {"replicaCount": 1, "tensorParallelSize": 2},
            "decode": {"replicaCount": 1, "tensorParallelSize": 2},
            "runtime": {
                "image": "ghcr.io/llm-d/xpu-vllm:v1",
                "modelServer": "vllm",
                "modelSource": "auto-cache",
                "storageVolumeId": _MODEL_MOUNT["storageVolumeId"],
            },
            "officialGuide": {"source": {"guide": "wide-ep", "commit": "a" * 40}},
        },
        yaml_dumps_all(planned_xpu["documents"], sort_keys=False),
    )


_DEEPSEEK_FACTS = {
    "family": "deepseek_v3",
    "experts": 256,
    "parametersBillions": 684.49,
    "weightGiB": 641.1,
    "expertFraction": 0.955,
    "fp8": True,
}
_QWEN_MOE_FACTS = {
    "family": "qwen3_moe",
    "experts": 128,
    "parametersBillions": 30.53,
    "weightGiB": 56.9,
    "expertFraction": 0.95,
    "fp8": False,
}


def _upstream_role(name: str, kv_role: str) -> dict:
    """A trimmed copy of the upstream NVIDIA wide-ep DisaggregatedSet role (8 ranks per pod, 2 pods)."""
    rank_ports = [{"containerPort": 8000 + rank, "name": f"rank{rank}", "protocol": "TCP"} for rank in range(8)]
    pod = {
        "serviceAccountName": "deepseek-r1",
        "containers": [
            {
                "name": "vllm",
                "image": "vllm/vllm-openai:v0.34.0",
                "command": ["/bin/bash", "-c"],
                "args": [
                    "START_RANK=$(( ${LWS_WORKER_INDEX:-0} * DP_SIZE_LOCAL ))\n"
                    "exec vllm serve \\\n"
                    "  deepseek-ai/DeepSeek-R1-0528 \\\n"
                    "  --enable-auto-tool-choice \\\n"
                    "  --tool-call-parser deepseek_v3 \\\n"
                    "  --chat-template /vllm-workspace/examples/tool_chat_template_deepseekr1.jinja \\\n"
                    "  --port 8000 \\\n"
                    "  --data-parallel-supervisor-port 8008 \\\n"
                    "  --enable-expert-parallel \\\n"
                    "  --tensor-parallel-size $TP_SIZE \\\n"
                    "  --data-parallel-size $((LWS_GROUP_SIZE * DP_SIZE_LOCAL)) \\\n"
                    "  --data-parallel-size-local $DP_SIZE_LOCAL \\\n"
                    "  --data-parallel-address ${LWS_LEADER_ADDRESS} \\\n"
                    "  --data-parallel-start-rank $START_RANK \\\n"
                    f'  --kv_transfer_config \'{{"kv_connector":"NixlConnector","kv_role":"{kv_role}"}}\' \\\n'
                    "  --moe-backend deep_gemm \\\n"
                    "  --all2all-backend deepep_v2 \\\n"
                    "  --shutdown-timeout 45"
                ],
                "env": [
                    {"name": "DP_SIZE_LOCAL", "value": "8"},
                    {"name": "TP_SIZE", "value": "1"},
                    {"name": "VLLM_USE_DEEP_GEMM", "value": "1"},
                ],
                "ports": [*rank_ports, {"containerPort": 8008, "name": "supervisor", "protocol": "TCP"}],
                "resources": {
                    "limits": {"ephemeral-storage": "1Ti", "memory": "512Gi", "nvidia.com/gpu": "8"},
                    "requests": {"cpu": 32, "ephemeral-storage": "1Ti", "memory": "512Gi", "nvidia.com/gpu": "8"},
                },
            }
        ],
    }
    if kv_role == "kv_consumer":
        pod["initContainers"] = [
            {
                "name": "routing-proxy",
                "args": ["--port=8000", "--data-parallel-size=8", "--kv-connector=nixlv2"],
                "image": "ghcr.io/llm-d/llm-d-routing-sidecar:v0.4.0",
                "restartPolicy": "Always",
                "ports": [dict(port) for port in rank_ports],
            }
        ]
    labels = {"llm-d.ai/guide": "wide-ep", "llm-d.ai/role": name, "llm-d.ai/inference-serving": "true"}
    return {
        "name": name,
        "metadata": {"labels": labels},
        "spec": {
            "replicas": 1,
            "leaderWorkerTemplate": {"size": 2, "workerTemplate": {"metadata": {"labels": labels}, "spec": pod}},
        },
    }


def _plan_upstream(model, facts, *, gpu_model, gpu_memory, gpus, gpus_per_node, image, node_labels=None, **requested):
    from llm_d_lens.deploy.guide_planning import plan_documents

    documents = [
        {
            "apiVersion": "disaggregatedset.x-k8s.io/v1",
            "kind": "DisaggregatedSet",
            "metadata": {"name": "wide-ep-nvidia-gpu-vllm"},
            "spec": {"roles": [_upstream_role("prefill", "kv_producer"), _upstream_role("decode", "kv_consumer")]},
        }
    ]
    accelerator = {"count": gpus, "memoryGiB": gpu_memory, "model": gpu_model}
    if node_labels is not None:
        accelerator = {"count": gpus}
    cluster = {
        "preflightPassed": True,
        "allocatable": {"cpu": 1024, "memoryGiB": 8192},
        "accelerator": accelerator,
        "nodes": [{"allocatable": {"nvidia.com/gpu": str(gpus_per_node)}, "labels": node_labels or {}}],
    }
    machine = {"cpu": {"logicalCores": 1024}, "memoryGiB": 8192, "accelerator": accelerator}
    body = {
        "guide": "wide-ep",
        "accelerator": "gpu",
        "modelServer": "vllm",
        "resourceBasis": "total",
        "runtimeImage": image,
        "runtimeImageOverride": True,
        "modelSource": "auto-cache",
        "_modelMount": _MODEL_MOUNT,
        **requested,
    }
    return documents, plan_documents(documents, model, machine, cluster, body, model_facts=facts)


def _role(planned: dict, name: str) -> dict:
    return next(role for role in planned["documents"][0]["spec"]["roles"] if role["name"] == name)


def test_wide_ep_keeps_the_upstream_deepseek_topology_on_h200():
    import copy

    source, planned = _plan_upstream(
        "deepseek-ai/DeepSeek-R1-0528",
        _DEEPSEEK_FACTS,
        gpu_model="NVIDIA H200",
        gpu_memory=141,
        gpus=32,
        gpus_per_node=8,
        image="vllm/vllm-openai:v0.34.0",
    )
    expected = copy.deepcopy(source)

    assert planned["validation"]["errors"] == []
    plan = planned["summary"]["wideEp"]
    assert plan["roles"]["prefill"]["ranks"] == plan["roles"]["decode"]["ranks"] == 16
    assert plan["kernelsSupported"] is True
    assert plan["routerTargetPorts"] == list(range(8000, 8008))
    for name in ("prefill", "decode"):
        role, upstream = _role(planned, name), next(r for r in expected[0]["spec"]["roles"] if r["name"] == name)
        assert role["spec"]["leaderWorkerTemplate"]["size"] == 2
        planned_vllm = role["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]["containers"][0]
        upstream_vllm = upstream["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]["containers"][0]
        for key in ("args", "ports", "resources"):
            assert planned_vllm[key] == upstream_vllm[key]
        assert {"name": "VLLM_USE_DEEP_GEMM", "value": "1"} in planned_vllm["env"]
    assert not any("allgather_reducescatter" in warning for warning in planned["validation"]["warnings"])
    assert any("RDMA" in warning for warning in planned["validation"]["warnings"])


def test_wide_ep_sizes_a_small_moe_model_for_a100_and_falls_back_from_deepep():
    _, planned = _plan_upstream(
        "Qwen/Qwen3-30B-A3B",
        _QWEN_MOE_FACTS,
        gpu_model="NVIDIA A100 80GB PCIe",
        gpu_memory=80,
        gpus=6,
        gpus_per_node=7,
        image="vllm/vllm-openai:v0.31.0",
    )

    assert planned["validation"]["errors"] == []
    plan = planned["summary"]["wideEp"]
    assert {role: item["ranks"] for role, item in plan["roles"].items()} == {"prefill": 2, "decode": 2}
    assert plan["kernelsSupported"] is False
    assert plan["all2allBackend"] == "allgather_reducescatter"
    assert plan["routerTargetPorts"] == [8000, 8001]
    for name in ("prefill", "decode"):
        role = _role(planned, name)
        pod = role["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]
        vllm = pod["containers"][0]
        script = vllm["args"][0]
        assert role["spec"]["leaderWorkerTemplate"]["size"] == 1
        assert {"name": "DP_SIZE_LOCAL", "value": "2"} in vllm["env"]
        assert all(entry["name"] != "VLLM_USE_DEEP_GEMM" for entry in vllm["env"])
        assert "--all2all-backend=allgather_reducescatter" in script
        assert "deep_gemm" not in script and "deepep" not in script
        assert "--tool-call-parser" not in script and "--enable-auto-tool-choice" not in script
        assert "--data-parallel-supervisor-port 8008" in script
        assert vllm["resources"]["requests"] == {
            "cpu": 8,
            "ephemeral-storage": "256Gi",
            "memory": "128Gi",
            "nvidia.com/gpu": "2",
        }
        assert [port["name"] for port in vllm["ports"]] == ["rank0", "rank1", "supervisor"]
    proxy = _role(planned, "decode")["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]["initContainers"][0]
    assert "--data-parallel-size=2" in proxy["args"]
    assert [port["name"] for port in proxy["ports"]] == ["rank0", "rank1"]
    warnings = " ".join(planned["validation"]["warnings"])
    assert "allgather_reducescatter" in warnings
    assert "older than the Guide's vllm/vllm-openai:v0.34.0" in warnings
    assert "RDMA" not in warnings


def test_wide_ep_reads_accelerator_model_and_memory_from_device_plugin_node_labels():
    _, planned = _plan_upstream(
        "Qwen/Qwen3-30B-A3B",
        _QWEN_MOE_FACTS,
        gpu_model="",
        gpu_memory=0,
        gpus=6,
        gpus_per_node=7,
        image="vllm/vllm-openai:v0.34.0",
        node_labels={"nvidia.com/gpu.product": "NVIDIA-A100-80GB-PCIe", "nvidia.com/gpu.memory": "81920"},
    )

    assert planned["validation"]["errors"] == []
    plan = planned["summary"]["wideEp"]
    assert plan["acceleratorModel"] == "NVIDIA-A100-80GB-PCIe"
    assert plan["acceleratorMemoryGiB"] == 80
    assert {role: item["ranks"] for role, item in plan["roles"].items()} == {"prefill": 2, "decode": 2}
    assert plan["kernelsSupported"] is False


def test_wide_ep_router_target_ports_follow_the_planned_ranks_per_pod():
    from llm_d_lens.configuration.router_compatibility import plan_wide_ep_target_ports

    upstream = {"router": {"modelServers": {"targetPorts": [{"number": 8000 + rank} for rank in range(8)]}}}
    plan_wide_ep_target_ports(upstream, 2)
    assert upstream["router"]["modelServers"]["targetPorts"] == [{"number": 8000}, {"number": 8001}]

    single = {"router": {"modelServers": {"targetPorts": [{"number": 8000}]}}}
    plan_wide_ep_target_ports(single, 2)
    assert single["router"]["modelServers"]["targetPorts"] == [{"number": 8000}]


def test_wide_ep_rejects_dense_models_and_oversized_rank_requests():
    _, dense = _plan_upstream(
        "Qwen/Qwen3-8B",
        {"family": "qwen3", "experts": 0, "weightGiB": 15.3, "expertFraction": None, "fp8": False},
        gpu_model="NVIDIA A100 80GB PCIe",
        gpu_memory=80,
        gpus=6,
        gpus_per_node=7,
        image="vllm/vllm-openai:v0.34.0",
    )
    assert any("dense model" in error for error in dense["validation"]["errors"])

    _, oversized = _plan_upstream(
        "Qwen/Qwen3-30B-A3B",
        _QWEN_MOE_FACTS,
        gpu_model="NVIDIA A100 80GB PCIe",
        gpu_memory=80,
        gpus=6,
        gpus_per_node=7,
        image="vllm/vllm-openai:v0.34.0",
        prefillDataParallelSize=4,
        decodeDataParallelSize=4,
    )
    assert any("needs 8 accelerators" in error for error in oversized["validation"]["errors"])

    _, invalid = _plan_upstream(
        "Qwen/Qwen3-30B-A3B",
        _QWEN_MOE_FACTS,
        gpu_model="NVIDIA A100 80GB PCIe",
        gpu_memory=80,
        gpus=6,
        gpus_per_node=7,
        image="vllm/vllm-openai:v0.34.0",
        decodeDataParallelSize=3,
    )
    assert invalid["validation"]["errors"] == []
    assert any("uses 3 ranks, which does not divide" in warning for warning in invalid["validation"]["warnings"])


def test_wide_ep_warns_when_requested_ranks_leave_little_kv_cache():
    _, planned = _plan_upstream(
        "deepseek-ai/DeepSeek-R1-0528",
        _DEEPSEEK_FACTS,
        gpu_model="NVIDIA H200",
        gpu_memory=141,
        gpus=32,
        gpus_per_node=8,
        image="vllm/vllm-openai:v0.34.0",
        decodeDataParallelSize=8,
    )
    assert planned["validation"]["errors"] == []
    assert planned["summary"]["wideEp"]["roles"]["decode"]["ranks"] == 8
    assert any("below the recommended 16" in warning for warning in planned["validation"]["warnings"])


def test_wide_ep_model_facts_reads_the_moe_layout():
    from llm_d_lens.deploy.providers.wide_ep import wide_ep_model_facts

    facts = wide_ep_model_facts(
        {"safetensors": {"parameters": {"BF16": 30_532_122_624}, "total": 30_532_122_624}},
        {
            "model_type": "qwen3_moe",
            "num_experts": 128,
            "num_hidden_layers": 48,
            "hidden_size": 2048,
            "moe_intermediate_size": 768,
            "decoder_sparse_step": 1,
            "mlp_only_layers": [],
        },
    )
    assert facts["experts"] == 128
    assert facts["weightGiB"] == 56.9
    assert facts["expertFraction"] == 0.95
    assert facts["fp8"] is False


_QWEN_235B_FACTS = {
    "family": "qwen3_moe",
    "experts": 128,
    "parametersBillions": 235.1,
    "weightGiB": 438.0,
    "expertFraction": 0.97,
    "fp8": False,
    "attentionHeads": 64,
}


def _plan_xpu_base(
    model, facts, *, xpus, memory=64, nodes=None, accelerator_model="Intel Data Center GPU Max 1550", **requested
):
    """Plan a trimmed copy of the upstream Intel XPU wide-ep base (2 pods x TP8, one rank per pod)."""
    from llm_d_lens.deploy.guide_planning import plan_documents

    labels = {"llm-d.ai/guide": "wide-ep", "llm-d.ai/role": "decode", "llm-d.ai/inference-serving": "true"}
    documents = [
        {
            "apiVersion": "leaderworkerset.x-k8s.io/v1",
            "kind": "LeaderWorkerSet",
            "metadata": {"name": "wide-ep-xpu-qwen3-235b", "labels": {"llm-d.ai/role": "decode"}},
            "spec": {
                "replicas": 1,
                "leaderWorkerTemplate": {
                    "size": 2,
                    "workerTemplate": {
                        "metadata": {"labels": labels},
                        "spec": {
                            "resourceClaims": [
                                {"name": "xpu-claim", "resourceClaimTemplateName": "xpu-qwen3-235b-claim"}
                            ],
                            "containers": [
                                {
                                    "name": "vllm",
                                    "image": "ghcr.io/llm-d/llm-d-xpu:v1.1.0",
                                    "command": ["/bin/bash", "-c"],
                                    "args": [
                                        "exec vllm serve Qwen/Qwen3-235B-A22B "
                                        "--tensor-parallel-size ${TP_SIZE} "
                                        "--data-parallel-size $((LWS_GROUP_SIZE * DP_SIZE_LOCAL)) "
                                        "--data-parallel-size-local $DP_SIZE_LOCAL "
                                        "--enable-expert-parallel --all2all-backend allgather_reducescatter"
                                    ],
                                    "env": [
                                        {"name": "DP_SIZE_LOCAL", "value": "1"},
                                        {"name": "TP_SIZE", "value": "8"},
                                        {"name": "CCL_LOCAL_SIZE", "value": "8"},
                                    ],
                                    "resources": {
                                        "limits": {"cpu": "64", "memory": "512Gi"},
                                        "requests": {"cpu": "64", "memory": "512Gi"},
                                        "claims": [{"name": "xpu-claim"}],
                                    },
                                }
                            ],
                        },
                    },
                },
            },
        },
        {
            "apiVersion": "resource.k8s.io/v1",
            "kind": "ResourceClaimTemplate",
            "metadata": {"name": "xpu-qwen3-235b-claim"},
            "spec": {
                "spec": {
                    "devices": {
                        "requests": [
                            {"name": "intel", "exactly": {"count": 8, "deviceClassName": "gpu.intel.com"}},
                            {"name": "nic", "exactly": {"count": 1, "deviceClassName": "dranet-rdma"}},
                        ]
                    }
                }
            },
        },
    ]
    accelerator = {"count": xpus, "memoryGiB": memory, "model": accelerator_model}
    cluster = {
        "preflightPassed": True,
        "allocatable": {"cpu": 1024, "memoryGiB": 8192},
        "accelerator": accelerator,
        "nodes": [
            {
                "name": name,
                "allocatable": {},
                "labels": {},
                "accelerators": {"intel-xpu": 8},
                "freeAccelerators": {"intel-xpu": free},
            }
            for name, free in (nodes or {}).items()
        ]
        or [{"allocatable": {}, "labels": {}}],
    }
    machine = {"cpu": {"logicalCores": 1024}, "memoryGiB": 8192, "accelerator": accelerator}
    body = {
        "guide": "wide-ep",
        "accelerator": "xpu",
        "modelServer": "vllm",
        "resourceBasis": "total",
        "runtimeImage": "ghcr.io/llm-d/llm-d-xpu:v1.1.0",
        "runtimeImageOverride": True,
        "modelSource": "auto-cache",
        "_modelMount": _MODEL_MOUNT,
        **requested,
    }
    planned = plan_documents(documents, model, machine, cluster, body, model_facts=facts)
    lws, claim = planned["documents"][0], planned["documents"][1]
    vllm = lws["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]["containers"][0]
    return planned, {
        "size": lws["spec"]["leaderWorkerTemplate"]["size"],
        "env": {
            entry["name"]: entry.get("value")
            for entry in vllm["env"]
            if entry["name"] in {"DP_SIZE_LOCAL", "TP_SIZE", "CCL_LOCAL_SIZE"}
        },
        "resources": vllm["resources"],
        "claims": [request["exactly"]["count"] for request in claim["spec"]["spec"]["devices"]["requests"]],
    }


def _wide_ep_errors(planned: dict) -> list[str]:
    return [error for error in planned["validation"]["errors"] if "Wide-EP" in error]


def test_wide_ep_keeps_the_upstream_xpu_topology_when_accelerators_suffice():
    planned, xpu = _plan_xpu_base("Qwen/Qwen3-235B-A22B", _QWEN_235B_FACTS, xpus=16)

    assert _wide_ep_errors(planned) == []
    assert planned["summary"]["wideEp"]["roles"]["decode"]["tensorParallelSize"] == 8
    assert xpu["size"] == 2
    assert xpu["env"] == {"DP_SIZE_LOCAL": "1", "TP_SIZE": "8", "CCL_LOCAL_SIZE": "8"}
    assert xpu["claims"] == [8, 1]
    assert xpu["resources"]["limits"] == {"cpu": "64", "memory": "512Gi"}
    assert not any("per rank instead" in warning for warning in planned["validation"]["warnings"])

    # Four requested ranks fit at TP4, so fewer cards are used than at the Guide's TP8.
    planned, xpu = _plan_xpu_base("Qwen/Qwen3-235B-A22B", _QWEN_235B_FACTS, xpus=32, decodeDataParallelSize=4)
    assert _wide_ep_errors(planned) == []
    assert xpu["size"] == 4
    assert xpu["env"]["TP_SIZE"] == "4"
    assert xpu["claims"] == [4, 1]
    assert planned["summary"]["requestedAccelerators"] == 16

    planned, xpu = _plan_xpu_base(
        "Qwen/Qwen3-235B-A22B", _QWEN_235B_FACTS, xpus=32, decodeDataParallelSize=4, decodeWideEpTensorParallelSize=8
    )
    assert _wide_ep_errors(planned) == []
    assert (xpu["size"], xpu["env"]["TP_SIZE"], xpu["claims"]) == (4, "8", [8, 1])
    assert planned["summary"]["requestedAccelerators"] == 32


def test_wide_ep_shrinks_xpu_tensor_parallelism_and_device_claim_when_accelerators_are_short():
    planned, xpu = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, xpus=8)

    assert _wide_ep_errors(planned) == []
    plan = planned["summary"]["wideEp"]["roles"]["decode"]
    assert (plan["ranks"], plan["tensorParallelSize"], plan["accelerators"]) == (2, 1, 2)
    assert xpu["size"] == 2
    assert xpu["env"] == {"DP_SIZE_LOCAL": "1", "TP_SIZE": "1", "CCL_LOCAL_SIZE": "1"}
    assert xpu["claims"] == [1, 1]
    assert xpu["resources"]["limits"] == {"cpu": 8, "memory": "64Gi"}
    assert planned["summary"]["requestedAccelerators"] == 2
    assert any("TP1 per rank instead of the Guide's TP8" in warning for warning in planned["validation"]["warnings"])

    planned, xpu = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, xpus=16, decodeWideEpTensorParallelSize=4)
    assert _wide_ep_errors(planned) == []
    assert (xpu["size"], xpu["env"]["TP_SIZE"], xpu["claims"]) == (2, "4", [4, 1])
    assert planned["summary"]["requestedAccelerators"] == 8


_FRAGMENTED_B60 = {
    "xpus": 22,
    "memory": 24,
    "accelerator_model": "Intel(R) Arc(TM) Pro B60",
    "nodes": {"smc-19": 8, "smc-22": 6, "smc-20": 4, "smc-18": 4},
    "resourceBasis": "available",
}


def test_wide_ep_places_xpu_pods_on_fragmented_free_accelerators():
    planned, xpu = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, **_FRAGMENTED_B60)

    assert _wide_ep_errors(planned) == []
    vllm = planned["documents"][0]["spec"]["leaderWorkerTemplate"]["workerTemplate"]["spec"]["containers"][0]
    env = {entry["name"]: entry.get("value") for entry in vllm["env"]}
    assert env["CCL_SYCL_ALLGATHERV_TMP_BUF"] == "1"
    assert env["CCL_SYCL_REDUCE_SCATTER_TMP_BUF"] == "1"
    assert env["CCL_SYCL_ALLTOALL_TMP_BUF"] == "1"
    assert env["CCL_ENABLE_SYCL_KERNELS"] == "0"
    plan = planned["summary"]["wideEp"]["roles"]["decode"]
    assert (plan["ranks"], plan["tensorParallelSize"], plan["accelerators"]) == (2, 2, 4)
    assert plan["placement"] == ["smc-18", "smc-18"] and xpu["size"] == 2

    # Pinned TP8 pods only fit the single node with 8 free cards.
    planned, _ = _plan_xpu_base(
        "Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, decodeWideEpTensorParallelSize=8, **_FRAGMENTED_B60
    )
    assert any("cannot place" in error and "smc-22 6" in error for error in _wide_ep_errors(planned))

    planned, _ = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, decodeWideEpReplicas=2, **_FRAGMENTED_B60)
    plan = planned["summary"]["wideEp"]["roles"]["decode"]
    assert (plan["replicas"], plan["accelerators"], len(plan["placement"])) == (2, 8, 4)

    planned, _ = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, decodeWideEpRanksPerPod=2, **_FRAGMENTED_B60)
    assert any("ranks per pod must be at most 1" in error for error in _wide_ep_errors(planned))


def test_wide_ep_picks_the_guide_image_unless_the_user_chose_one(monkeypatch):
    from dataclasses import replace

    from llm_d_lens.configuration.service import _pin_runtime_image
    from llm_d_lens.deploy.providers import hardware_profile

    old = "ghcr.io/llm-d/llm-d-xpu:v1.0.0"
    profile = hardware_profile.active_profile("xpu")
    older_profile = replace(profile, deployment=replace(profile.deployment, runtime_image=old))
    monkeypatch.setattr(hardware_profile, "active_profile", lambda _accelerator: older_profile)
    planned, _ = _plan_xpu_base(
        "Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, xpus=8, runtimeImage=old, runtimeImageOverride=False
    )
    assert planned["summary"]["runtimeImage"] == "ghcr.io/llm-d/llm-d-xpu:v1.1.0"
    assert any(
        "Using the Guide's runtime image ghcr.io/llm-d/llm-d-xpu:v1.1.0" in w for w in planned["validation"]["warnings"]
    )
    content = {
        "hardware_profile": "intel-xpu",
        "runtime": {"image": old},
        "officialGuide": {
            "source": {"guide": "wide-ep"},
            "renderedManifest": "kind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n      - name: vllm\n        image: ghcr.io/llm-d/llm-d-xpu:v1.1.0\n        args: [vllm serve m]\n",
        },
    }
    _pin_runtime_image(content)
    assert content["runtime"] == {"image": "ghcr.io/llm-d/llm-d-xpu:v1.1.0", "guideImageAdopted": True}

    planned, _ = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, xpus=8, runtimeImage=old)
    assert planned["summary"]["runtimeImage"] == old
    assert not any("Using the Guide's runtime image" in w for w in planned["validation"]["warnings"])


def test_wide_ep_kv_headroom_objective_uses_more_cards_while_placement_fits():
    planned, _ = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, wideEpObjective="kv-headroom", **_FRAGMENTED_B60)

    plan = planned["summary"]["wideEp"]["roles"]["decode"]
    assert (plan["ranks"], plan["tensorParallelSize"], plan["accelerators"]) == (8, 2, 16)
    assert len(plan["placement"]) == 8

    invalid, _ = _plan_xpu_base("Qwen/Qwen3-30B-A3B", _QWEN_MOE_FACTS, xpus=22, wideEpObjective="fastest")
    assert any("wideEpObjective must be one of" in error for error in invalid["validation"]["errors"])


def test_pack_pods_best_fit_and_joint_demands():
    from llm_d_lens.deploy.providers.wide_ep import pack_pods, wide_ep_pod_demands

    assert pack_pods([("prefill", 4), ("decode", 4), ("decode", 2)], {"a": 8, "b": 6}) == {
        "prefill": ["b"],
        "decode": ["a", "b"],
    }
    assert pack_pods([("decode", 8), ("decode", 8)], {"a": 8, "b": 6, "c": 4}) is None

    documents = [
        {
            "apiVersion": "leaderworkerset.x-k8s.io/v1",
            "kind": "LeaderWorkerSet",
            "metadata": {"name": "decode", "labels": {"llm-d.ai/role": "decode"}},
            "spec": {
                "replicas": 2,
                "leaderWorkerTemplate": {
                    "size": 3,
                    "workerTemplate": {
                        "metadata": {"labels": {"llm-d.ai/role": "decode", "llm-d.ai/inference-serving": "true"}},
                        "spec": {
                            "resourceClaims": [{"name": "xpu", "resourceClaimTemplateName": "xpu-claim"}],
                            "containers": [
                                {
                                    "name": "vllm",
                                    "image": "ghcr.io/llm-d/llm-d-xpu:v1.1.0",
                                    "args": ["vllm serve model"],
                                    "env": [{"name": "DP_SIZE_LOCAL", "value": "1"}],
                                }
                            ],
                        },
                    },
                },
            },
        },
        {
            "kind": "ResourceClaimTemplate",
            "metadata": {"name": "xpu-claim"},
            "spec": {
                "spec": {
                    "devices": {
                        "requests": [
                            {"name": "intel", "exactly": {"count": 2, "deviceClassName": "gpu.intel.com"}},
                            {"name": "nic", "exactly": {"count": 1, "deviceClassName": "dranet-rdma"}},
                        ]
                    }
                }
            },
        },
    ]
    assert wide_ep_pod_demands(documents) == [("decode", 2)] * 6


def test_wide_ep_rejects_an_xpu_model_that_cannot_fit_the_free_accelerators():
    planned, xpu = _plan_xpu_base("Qwen/Qwen3-235B-A22B", _QWEN_235B_FACTS, xpus=8)

    assert any("needs 16 accelerators" in error for error in _wide_ep_errors(planned))
    assert xpu["env"]["TP_SIZE"] == "8"
    assert xpu["claims"] == [8, 1]
