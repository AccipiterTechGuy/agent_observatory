"""LLM Lab — the vLLM engine beside llama-server.

A registry row with ``engine: vllm`` starts ``vllm serve`` instead of llama-server. Measured
2026-10-26 on this box's RTX 3090 (Qwen3.8-27B 4-bit, 3K-token agent briefing, 400 tokens out):
vLLM ran 160 tok/s across 4 parallel agents where llama.cpp ran 92, so the Lab's default moved
to vLLM. These tests pin the launch contract without starting a GPU process: the argv, the
child's environment, the readiness budget, the start pre-checks, and that stop recognises a
``vllm serve`` process it did not start.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from llm_lab import server_ctl
from llm_lab.config import LabConfig, ServerCfg


def _cfg(tmp_path, **server):
    return LabConfig(server=ServerCfg(**server), runs_dir=tmp_path)


def _vllm_row(model_dir, **over):
    row = {"id": "qwen38-27b-vllm", "engine": "vllm", "path": str(model_dir),
           "recommended_ctx": 16384, "gpu_memory_utilization": 0.9, "max_num_seqs": 8,
           "supports_tools": True, "tool_call_parser": "qwen3_coder",
           "reasoning_parser": "qwen3", "vram_mib": 21000, "port": 8090,
           "extra_args": ["--kv-cache-dtype", "bfloat16", "--attention-backend", "FLASH_ATTN"]}
    row.update(over)
    return row


@pytest.fixture()
def thinking_on(monkeypatch):
    monkeypatch.setattr(server_ctl, "_thinking_on", True)


def test_a_row_without_an_engine_is_llama_cpp():
    assert server_ctl.engine_of({"id": "x"}) == "llamacpp"
    assert server_ctl.engine_of({"id": "x", "engine": " vLLM "}) == "vllm"


def test_the_vllm_argv_names_the_server_after_the_registry_id(tmp_path, thinking_on):
    """wavefront sends WAVEFRONT_MODEL = the registry id, and vLLM 404s any other model name —
    so the served name IS the id, or every local agent call fails."""
    cfg = _cfg(tmp_path)
    argv = server_ctl._build_argv(cfg, _vllm_row(tmp_path), "/venv/bin/vllm")
    assert argv[:3] == ["/venv/bin/vllm", "serve", str(tmp_path)]
    pairs = dict(zip(argv, argv[1:]))
    assert pairs["--served-model-name"] == "qwen38-27b-vllm"
    assert pairs["--port"] == "8090" and pairs["--host"] == "127.0.0.1"
    assert pairs["--max-model-len"] == "16384"
    assert pairs["--gpu-memory-utilization"] == "0.9"
    assert pairs["--max-num-seqs"] == "8"
    assert pairs["--tool-call-parser"] == "qwen3_coder" and "--enable-auto-tool-choice" in argv
    assert pairs["--reasoning-parser"] == "qwen3"
    assert "--enable-prefix-caching" in argv
    assert argv[-4:] == ["--kv-cache-dtype", "bfloat16", "--attention-backend", "FLASH_ATTN"], \
        "the row's card-specific workarounds go last, so they win over any default"
    assert "--default-chat-template-kwargs" not in argv


def test_thinking_off_reaches_vllm_as_a_default_template_kwarg(tmp_path, monkeypatch):
    monkeypatch.setattr(server_ctl, "_thinking_on", False)
    argv = server_ctl._build_argv(_cfg(tmp_path), _vllm_row(tmp_path), "vllm")
    i = argv.index("--default-chat-template-kwargs")
    assert argv[i + 1] == '{"enable_thinking": false}'


def test_no_tool_parser_without_tool_support(tmp_path, thinking_on):
    argv = server_ctl._build_argv(_cfg(tmp_path), _vllm_row(tmp_path, supports_tools=False), "v")
    assert "--enable-auto-tool-choice" not in argv and "--tool-call-parser" not in argv


def test_a_llama_cpp_row_still_builds_llama_server(tmp_path, thinking_on):
    row = {"id": "g", "path": "/m/model.gguf", "port": 8090}
    argv = server_ctl._build_argv(_cfg(tmp_path, bin="/llama/bin/llama-server"), row)
    assert argv[0] == "/llama/bin/llama-server" and argv[1:3] == ["-m", "/m/model.gguf"]
    assert "serve" not in argv


def test_the_vllm_child_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    cfg = _cfg(tmp_path, vllm_env={"HF_HOME": "/models/hf", "HF_HUB_OFFLINE": "0"})
    env = server_ctl._child_env(cfg, _vllm_row(tmp_path), "/opt/vllm/.venv/bin/vllm")
    venv_bin = str(Path("/opt/vllm/.venv/bin"))          # the OS's own spelling of that path
    assert env["PATH"].split(os.pathsep)[0] == venv_bin, "ninja comes from the venv"
    assert env["VIRTUAL_ENV"] == str(Path("/opt/vllm/.venv"))
    assert env["VLLM_USE_FLASHINFER_SAMPLER"] == "0"
    assert env["VLLM_NO_USAGE_STATS"] == "1" and env["DO_NOT_TRACK"] == "1"
    assert env["HF_HOME"] == "/models/hf"
    assert env["HF_HUB_OFFLINE"] == "0", "the config's vllm_env overrides the engine default"
    assert server_ctl._child_env(cfg, {"id": "g"}, "/llama-server") is None, \
        "llama-server keeps inheriting the observatory's environment, unchanged"


def test_the_readiness_budget_follows_the_engine(tmp_path):
    cfg = _cfg(tmp_path)
    assert server_ctl._ready_timeout(cfg, {"id": "g"}) == 120
    assert server_ctl._ready_timeout(cfg, _vllm_row(tmp_path)) == 900
    assert server_ctl._ready_timeout(cfg, _vllm_row(tmp_path, start_timeout_s=300)) == 300


@pytest.fixture()
def one_row(monkeypatch):
    rows = []
    monkeypatch.setattr(server_ctl, "_registry_rows", lambda: rows)
    monkeypatch.setattr(server_ctl, "_proc", None)
    monkeypatch.setattr(server_ctl, "_proc_meta", {})
    # the capability cache is module state: restore it whatever the test does
    for name in ("_cached_props", "_cached_props_model_id", "_cached_props_attempted"):
        monkeypatch.setattr(server_ctl, name, getattr(server_ctl, name))
    return rows


def test_start_refuses_a_missing_model_directory(tmp_path, one_row):
    one_row.append(_vllm_row(tmp_path / "absent"))
    res = server_ctl.start_lab(_cfg(tmp_path), "qwen38-27b-vllm")
    assert res["ok"] is False and "model directory not found" in res["error"]


def test_start_refuses_a_missing_vllm_binary(tmp_path, one_row):
    one_row.append(_vllm_row(tmp_path))
    res = server_ctl.start_lab(_cfg(tmp_path, vllm_bin=str(tmp_path / "no-vllm")),
                               "qwen38-27b-vllm")
    assert res["ok"] is False and res["error"].startswith("vLLM binary not found")


def test_start_refuses_an_unknown_engine(tmp_path, one_row):
    one_row.append(_vllm_row(tmp_path, engine="tensorrt"))
    res = server_ctl.start_lab(_cfg(tmp_path), "qwen38-27b-vllm")
    assert res["ok"] is False and "unknown engine 'tensorrt'" in res["error"]


def test_start_launches_vllm_and_caches_the_rows_tool_support(tmp_path, one_row, monkeypatch,
                                                              thinking_on):
    """The whole start path with the GPU process stubbed: the right argv and env reach Popen,
    the result names the engine, and the capability cache (llama-server's /props) is filled
    from the row — vLLM has no /props."""
    fake_bin = tmp_path / "venv" / "bin" / "vllm"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("", encoding="utf-8")
    one_row.append(_vllm_row(tmp_path))
    seen = {}

    class _Proc:
        pid = 4242

        def poll(self):
            return None

    def _popen(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env")
        return _Proc()

    monkeypatch.setattr(server_ctl.subprocess, "Popen", _popen)
    monkeypatch.setattr(server_ctl, "_http_ready", lambda *a, **k: False)
    monkeypatch.setattr(server_ctl, "_wait_ready", lambda url, timeout: server_ctl.Probe(True))
    monkeypatch.setattr(server_ctl, "other_model_servers", lambda cfg: [])
    monkeypatch.setattr(server_ctl, "_vram_free_mib", lambda: 24000)
    monkeypatch.setattr(server_ctl, "_LOG_DIR", tmp_path / "logs")

    res = server_ctl.start_lab(_cfg(tmp_path, vllm_bin=str(fake_bin)), "qwen38-27b-vllm")
    assert res["ok"] is True and res["engine"] == "vllm" and res["pid"] == 4242, res
    assert seen["argv"][:2] == [str(fake_bin), "serve"]
    assert seen["env"]["VLLM_USE_FLASHINFER_SAMPLER"] == "0"
    assert server_ctl.cached_tools_supported() is True
    assert server_ctl.cached_props()["engine"] == "vllm"


def test_stop_recognises_an_external_vllm_server(monkeypatch):
    class _P:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return {1: ["/v/.venv/bin/python", "/v/.venv/bin/vllm", "serve", "/m", "--port", "8090"],
                    2: ["/l/llama-server", "-m", "x.gguf"],
                    3: ["python3", "-m", "http.server", "8090"]}[self.pid]

    monkeypatch.setattr(server_ctl.psutil, "Process", _P)
    assert server_ctl._is_llama_server(1) is True
    assert server_ctl._is_llama_server(2) is True
    assert server_ctl._is_llama_server(3) is False, "never kill an unrelated listener"


def test_vllm_serves_any_model_name_like_llama_server(tmp_path):
    """The Lab chat and HoloChat send "llm-lab", a local-agent variant its label, the claude
    harness Claude Code's own names. vLLM 404s a name it does not serve unless validation is
    off; llama-server never checked. Without this flag every one of those callers breaks."""
    env = server_ctl._child_env(_cfg(tmp_path), _vllm_row(tmp_path), "/v/bin/vllm")
    assert env["VLLM_SKIP_MODEL_NAME_VALIDATION"] == "1"
    assert env["FLASHINFER_NO_DOWNLOAD"] == "1"


def test_a_tools_row_without_a_parser_is_refused(tmp_path, one_row):
    """vLLM 400s every request that sends tools unless auto tool choice (and so a parser) is on."""
    fake_bin = tmp_path / "vllm"
    fake_bin.write_text("", encoding="utf-8")
    one_row.append(_vllm_row(tmp_path, tool_call_parser=""))
    res = server_ctl.start_lab(_cfg(tmp_path, vllm_bin=str(fake_bin)), "qwen38-27b-vllm")
    assert res["ok"] is False and "tool_call_parser" in res["error"]


def test_the_vram_gate_uses_vllms_whole_card_claim(tmp_path, one_row, monkeypatch):
    """vLLM claims gpu_memory_utilization x the whole card at start; the gate must ask for that,
    not just the row's vram_mib, or it admits a start vLLM itself then refuses."""
    fake_bin = tmp_path / "vllm"
    fake_bin.write_text("", encoding="utf-8")
    one_row.append(_vllm_row(tmp_path, vram_mib=10000))
    monkeypatch.setattr(server_ctl, "_http_ready", lambda *a, **k: False)
    monkeypatch.setattr(server_ctl, "other_model_servers", lambda cfg: [])
    monkeypatch.setattr(server_ctl, "_vram_total_mib", lambda: 24576)
    monkeypatch.setattr(server_ctl, "_vram_free_mib", lambda: 21000)   # > 10000+512, < 0.9*24576
    res = server_ctl.start_lab(_cfg(tmp_path, vllm_bin=str(fake_bin)), "qwen38-27b-vllm")
    assert res["ok"] is False and res["vram_need_mib"] == int(0.9 * 24576), res


def test_stop_reaches_an_untracked_vllm_through_its_enginecore_listener(monkeypatch):
    """After an observatory restart the Lab has no handle. vLLM forks EngineCore after binding
    the port, so ``ss`` may list the worker first — titled ``VLLM::EngineCore``, no "vllm serve"
    in its cmdline. Stop must still recognise the server and kill its process group."""
    procs = {
        200: (["VLLM::EngineCore"], 100),
        100: (["/v/.venv/bin/python", "/v/.venv/bin/vllm", "serve", "/m", "--port", "8090"], 1),
        1: (["/sbin/init"], None),
    }

    class _P:
        def __init__(self, pid):
            self.pid = pid

        def cmdline(self):
            return procs[self.pid][0]

        def parent(self):
            ppid = procs[self.pid][1]
            return _P(ppid) if ppid else None

    killed = []
    monkeypatch.setattr(server_ctl.psutil, "Process", _P)
    monkeypatch.setattr(server_ctl, "_pids_listening_on", lambda port: [200, 100])
    monkeypatch.setattr(server_ctl, "_http_ready", lambda *a, **k: True)
    monkeypatch.setattr(server_ctl, "_kill_pid", killed.append)
    monkeypatch.setattr(server_ctl, "_proc", None)
    monkeypatch.setattr(server_ctl, "_proc_meta", {})
    res = server_ctl.stop_lab(LabConfig(server=ServerCfg()))
    assert res["ok"] is True and res["external"] is True and killed == [200], res


def test_a_llama_cpp_argv_is_unchanged_golden(tmp_path, thinking_on):
    """The llama.cpp launch is byte-for-byte what it was before vLLM existed."""
    row = {"id": "q", "path": "/m/q.gguf", "recommended_ctx": 65536,
           "recommended_kv_quant": "q8_0", "recommended_n_cpu_moe": 8, "port": 8090,
           "mmproj_path": "/m/mm.gguf", "extra_args": ["--temp", "0.6"]}
    argv = server_ctl._build_argv(_cfg(tmp_path, bin="/l/llama-server"), row)
    assert argv == ["/l/llama-server", "-m", "/m/q.gguf", "--host", "127.0.0.1", "--port", "8090",
                    "-c", "65536", "--flash-attn", "on", "--cache-type-k", "q8_0",
                    "--cache-type-v", "q8_0", "-ngl", "999", "--jinja", "--n-cpu-moe", "8",
                    "--mmproj", "/m/mm.gguf", "--temp", "0.6"]


def test_thinking_reaches_the_reader_under_either_field_name():
    """llama-server streams thinking as reasoning_content, vLLM as reasoning."""
    from api.chat_history import _compaction_text
    for key in ("reasoning_content", "reasoning"):
        data = {"choices": [{"message": {"content": "", key: "summary text"}}]}
        assert _compaction_text(data) == "summary text", key
