import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fetch_source
from fetch_source import get_explorer_url, fetch_and_parse


def test_get_explorer_url_etherscan_chain():
    url = get_explorer_url("ethereum")
    assert "etherscan" in url or "chainid=1" in url


def test_get_explorer_url_blockscout_chain():
    url = get_explorer_url("soneium")
    assert "blockscout" in url or "soneium" in url


def test_get_explorer_url_sourcify_chain():
    assert get_explorer_url("tempo") == "https://contracts.tempo.xyz"
    assert get_explorer_url("zora") == "https://sourcify.dev/server"


def test_get_explorer_url_okx_chain():
    url = get_explorer_url("xlayer")
    assert "web3.okx.com" in url and "chainShortName=xlayer" in url


def test_get_explorer_url_new_chains():
    assert get_explorer_url("linea") == "https://api.etherscan.io/v2/api?chainid=59144"
    assert get_explorer_url("megaeth") == "https://api.etherscan.io/v2/api?chainid=4326"
    assert get_explorer_url("arc") == "https://api.etherscan.io/v2/api?chainid=5042"
    assert get_explorer_url("zksync") == "https://block-explorer-api.mainnet.zksync.io/api"
    assert get_explorer_url("elysium") == "https://elysium.kinetiq.xyz/api"


def test_get_explorer_url_unknown_chain():
    import pytest
    with pytest.raises(KeyError):
        get_explorer_url("solana")


def test_fetch_and_parse_verified(tmp_path):
    """Mock a verified single-file Etherscan response."""
    mock_response = {
        "result": [{
            "ContractName": "TestHook",
            "SourceCode": "pragma solidity ^0.8.0; contract TestHook {}",
            "Proxy": "0",
            "Implementation": "",
        }]
    }
    response_file = tmp_path / "response.json"
    response_file.write_text(json.dumps(mock_response))

    meta = fetch_and_parse(str(response_file), outdir=str(tmp_path / "sources"))

    assert meta["contractName"] == "TestHook"
    assert meta["verified"] is True
    assert meta["proxy"] is False
    assert os.path.exists(tmp_path / "sources" / "main.sol")


def test_fetch_and_parse_not_verified(tmp_path):
    """Unverified contract returns verified=False."""
    mock_response = {
        "result": [{
            "ContractName": "",
            "SourceCode": "",
            "Proxy": "0",
            "Implementation": "",
        }]
    }
    response_file = tmp_path / "response.json"
    response_file.write_text(json.dumps(mock_response))

    meta = fetch_and_parse(str(response_file), outdir=str(tmp_path / "sources"))

    assert meta["verified"] is False


def test_fetch_and_parse_proxy(tmp_path):
    """Proxy contract is detected."""
    mock_response = {
        "result": [{
            "ContractName": "ProxyHook",
            "SourceCode": "contract Proxy {}",
            "Proxy": "1",
            "Implementation": "0x1234567890abcdef1234567890abcdef12345678",
        }]
    }
    response_file = tmp_path / "response.json"
    response_file.write_text(json.dumps(mock_response))

    meta = fetch_and_parse(str(response_file), outdir=str(tmp_path / "sources"))

    assert meta["proxy"] is True
    assert meta["implementation"] == "0x1234567890abcdef1234567890abcdef12345678"


def test_fetch_and_parse_okx(tmp_path):
    """OKX responses use the OKX parser."""
    mock_response = {
        "data": [{
            "contractName": "OkxHook",
            "sourceCode": "contract OkxHook {}",
            "proxy": "0",
            "implementation": "",
        }]
    }
    response_file = tmp_path / "response.json"
    response_file.write_text(json.dumps(mock_response))

    meta = fetch_and_parse(str(response_file), outdir=str(tmp_path / "sources"), explorer_type="okx")

    assert meta["contractName"] == "OkxHook"
    assert meta["verified"] is True


def test_blockscout_v2_proxy_implementation_uses_native_v2_endpoint(tmp_path, monkeypatch):
    """Proxy resolution keeps both Blockscout requests on the native v2 API."""
    proxy_address = "0x1111111111111111111111111111111111111111"
    implementation_address = "0x2222222222222222222222222222222222222222"
    responses = [
        {
            "name": "ProxyHook",
            "is_verified": True,
            "file_path": "src/ProxyHook.sol",
            "source_code": "contract ProxyHook {}",
            "additional_sources": [],
            "proxy_type": "eip1967",
            "implementations": [{"address": implementation_address, "name": "ImplHook"}],
        },
        {
            "name": "ImplHook",
            "is_verified": True,
            "file_path": "src/ImplHook.sol",
            "source_code": "contract ImplHook {}",
            "additional_sources": [],
            "proxy_type": None,
            "implementations": [],
        },
    ]
    requested_urls = []

    def fake_curl(args, capture_output, text):
        requested_urls.append(args[-1])
        output_path = Path(args[args.index("-o") + 1])
        output_path.write_text(json.dumps(responses[len(requested_urls) - 1]))
        return subprocess.CompletedProcess(args, 0, stdout="200", stderr="")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fetch_source.subprocess, "run", fake_curl)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fetch_source.py",
            "robinhood",
            proxy_address,
            "--output",
            "source_meta.json",
            "--outdir",
            ".sources",
        ],
    )

    fetch_source.main()

    assert requested_urls == [
        f"https://robinhoodchain.blockscout.com/api/v2/smart-contracts/{proxy_address}",
        f"https://robinhoodchain.blockscout.com/api/v2/smart-contracts/{implementation_address}",
    ]
    assert json.loads(Path("source_meta.json").read_text())["contractName"] == "ImplHook"
    assert Path(".sources/src_ImplHook.sol").exists()


# --- fetch_with_retry ---

from fetch_source import fetch_with_retry


def _fake_curl(script, monkeypatch):
    """Fake subprocess.run for curl. script is a list of (http_code, body);
    http_code None simulates a curl-level failure (nonzero exit)."""
    import fetch_source as fs
    calls = []
    sleeps = []

    def fake_run(cmd, capture_output=True, text=True):
        idx = min(len(calls), len(script) - 1)
        calls.append(list(cmd))
        code, body = script[idx]
        out_path = cmd[cmd.index("-o") + 1]

        class Result:
            pass

        r = Result()
        if code is None:
            r.returncode = 56
            r.stdout = ""
            r.stderr = "curl: (56) connection reset"
            return r
        with open(out_path, "w") as f:
            f.write(body)
        r.returncode = 0
        r.stdout = str(code)
        r.stderr = ""
        return r

    monkeypatch.setattr(fs.subprocess, "run", fake_run)
    monkeypatch.setattr(fs.time, "sleep", lambda s: sleeps.append(s))
    return calls, sleeps


def test_fetch_with_retry_success_first_try(tmp_path, monkeypatch):
    calls, sleeps = _fake_curl([(200, '{"message":"OK"}')], monkeypatch)
    out = str(tmp_path / "resp.json")
    code = fetch_with_retry("http://example/api", out)
    assert code == "200"
    assert len(calls) == 1
    assert sleeps == []


def test_fetch_with_retry_transient_500_then_success(tmp_path, monkeypatch):
    """Blockscout intermittent 500s are retried until a good response."""
    calls, sleeps = _fake_curl(
        [(500, '{"message":"Something went wrong.","result":null,"status":"0"}'),
         (500, '{"message":"Something went wrong.","result":null,"status":"0"}'),
         (200, '{"message":"OK","result":[{}]}')],
        monkeypatch,
    )
    out = str(tmp_path / "resp.json")
    code = fetch_with_retry("http://example/api", out)
    assert code == "200"
    assert len(calls) == 3
    assert len(sleeps) == 2
    assert json.load(open(out))["message"] == "OK"


def test_fetch_with_retry_rate_limit_429(tmp_path, monkeypatch):
    calls, _ = _fake_curl([(429, "rate limited"), (200, '{"ok":1}')], monkeypatch)
    code = fetch_with_retry("http://example/api", str(tmp_path / "r.json"))
    assert code == "200"
    assert len(calls) == 2


def test_fetch_with_retry_curl_failure_retried(tmp_path, monkeypatch):
    calls, _ = _fake_curl([(None, ""), (200, '{"ok":1}')], monkeypatch)
    code = fetch_with_retry("http://example/api", str(tmp_path / "r.json"))
    assert code == "200"
    assert len(calls) == 2


def test_fetch_with_retry_empty_body_retried(tmp_path, monkeypatch):
    """An empty 200 response (observed from Robinhood Blockscout) is transient."""
    calls, _ = _fake_curl([(200, ""), (200, '{"ok":1}')], monkeypatch)
    code = fetch_with_retry("http://example/api", str(tmp_path / "r.json"))
    assert code == "200"
    assert len(calls) == 2


def test_fetch_with_retry_gives_up_after_max_attempts(tmp_path, monkeypatch):
    calls, sleeps = _fake_curl([(500, '{"message":"Something went wrong."}')], monkeypatch)
    code = fetch_with_retry("http://example/api", str(tmp_path / "r.json"), max_attempts=5)
    assert code == "500"
    assert len(calls) == 5
    assert len(sleeps) == 4


def test_fetch_with_retry_404_not_retried(tmp_path, monkeypatch):
    """404 (e.g. Sourcify not-found) is a definitive answer, not transient."""
    calls, _ = _fake_curl([(404, '{"error":"not found"}')], monkeypatch)
    code = fetch_with_retry("http://example/api", str(tmp_path / "r.json"))
    assert code == "404"
    assert len(calls) == 1


def test_fetch_with_retry_sends_browser_user_agent(tmp_path, monkeypatch):
    import fetch_source as fs
    calls, _ = _fake_curl([(200, '{"ok":1}')], monkeypatch)
    fs.fetch_with_retry("http://x", str(tmp_path / "r.json"))
    cmd = calls[0]
    assert "-A" in cmd and cmd[cmd.index("-A") + 1] == fs.FETCH_USER_AGENT
    assert "-H" in cmd and cmd[cmd.index("-H") + 1] == "Accept: application/json"


def test_fetch_with_retry_bot_challenge_403_retried(tmp_path, monkeypatch):
    # Cloudflare's challenge answers 403 with an HTML page; a later attempt gets the JSON.
    import fetch_source as fs
    calls, _ = _fake_curl(
        [(403, "<!DOCTYPE html><title>Just a moment...</title>"), (200, '{"is_verified":true}')],
        monkeypatch,
    )
    code = fs.fetch_with_retry("http://x", str(tmp_path / "r.json"))
    assert code == "200"
    assert len(calls) == 2


def test_user_agent_is_not_chrome():
    """Cloudflare on robinhoodchain.blockscout.com challenges any UA containing
    "Chrome" (observed 2026-09-10, 32/32 addresses); Safari/Firefox strings
    pass. Guard against someone switching back to a Chrome string."""
    assert "Chrome" not in fetch_source.FETCH_USER_AGENT
    assert fetch_source.FETCH_USER_AGENT.startswith("Mozilla/5.0")
    assert fetch_source.FETCH_USER_AGENT.endswith("hooklist-fetch")


# --- fallback explorers ---

ETHERSCAN_UNVERIFIED = {"status": "1", "result": [{"ContractName": "", "SourceCode": "", "Proxy": "0", "Implementation": ""}]}
ETHERSCAN_VERIFIED = {"status": "1", "result": [{"ContractName": "EtherscanHook", "SourceCode": "contract EtherscanHook {}", "Proxy": "0", "Implementation": ""}]}
SOURCIFY_VERIFIED = {
    "match": "exact_match",
    "compilation": {"name": "SourcifyHook"},
    "sources": {"src/SourcifyHook.sol": {"content": "contract SourcifyHook {}"}},
    "proxyResolution": None,
}
BLOCKSCOUT_UNVERIFIED = {"is_verified": False}
HOOK_ADDRESS = "0x3333333333333333333333333333333333332888"


def _run_main(tmp_path, monkeypatch, chain, replies, api_key="KEY"):
    """Run fetch_source.main against scripted (http_code, body) replies, one per request."""
    requested_urls = []

    def fake_curl(args, capture_output, text):
        requested_urls.append(args[-1])
        code, body = replies[len(requested_urls) - 1]
        Path(args[args.index("-o") + 1]).write_text(json.dumps(body))
        return subprocess.CompletedProcess(args, 0, stdout=code, stderr="")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(fetch_source.subprocess, "run", fake_curl)
    monkeypatch.setattr(fetch_source.time, "sleep", lambda s: None)
    argv = ["fetch_source.py", chain, HOOK_ADDRESS, "--output", "source_meta.json", "--outdir", ".sources"]
    if api_key:
        argv += ["--api-key", api_key]
    monkeypatch.setattr(sys, "argv", argv)
    exit_code = 0
    try:
        fetch_source.main()
    except SystemExit as e:
        exit_code = e.code
    meta = json.loads(Path("source_meta.json").read_text()) if Path("source_meta.json").exists() else None
    return exit_code, requested_urls, meta


def test_fallback_to_sourcify_when_chain_explorer_unverified(tmp_path, monkeypatch):
    exit_code, urls, meta = _run_main(
        tmp_path, monkeypatch, "base", [("200", ETHERSCAN_UNVERIFIED), ("200", SOURCIFY_VERIFIED)]
    )
    assert exit_code == 0
    assert urls[0].startswith("https://api.etherscan.io/v2/api?chainid=8453")
    assert urls[1] == (
        f"https://sourcify.dev/server/v2/contract/8453/{HOOK_ADDRESS}"
        "?fields=sources,compilation,proxyResolution"
    )
    assert len(urls) == 2
    assert meta["verified"] is True
    assert meta["contractName"] == "SourcifyHook"
    assert meta["verifiedOn"] == "sourcify"


def test_fallback_to_etherscan_when_blockscout_and_sourcify_unverified(tmp_path, monkeypatch):
    exit_code, urls, meta = _run_main(
        tmp_path,
        monkeypatch,
        "robinhood",
        [("200", BLOCKSCOUT_UNVERIFIED), ("404", {"error": "not found"}), ("200", ETHERSCAN_VERIFIED)],
    )
    assert exit_code == 0
    assert urls[0] == f"https://robinhoodchain.blockscout.com/api/v2/smart-contracts/{HOOK_ADDRESS}"
    assert urls[1].startswith("https://sourcify.dev/server/v2/contract/4663/")
    assert urls[2].startswith("https://api.etherscan.io/v2/api?chainid=4663&")
    assert meta["verifiedOn"] == "etherscan"
    assert meta["contractName"] == "EtherscanHook"


def test_chain_explorer_verified_needs_no_fallback(tmp_path, monkeypatch):
    exit_code, urls, meta = _run_main(tmp_path, monkeypatch, "base", [("200", ETHERSCAN_VERIFIED)])
    assert exit_code == 0
    assert len(urls) == 1
    assert meta["verifiedOn"] == "etherscan"


def test_etherscan_fallback_skipped_without_api_key(tmp_path, monkeypatch):
    exit_code, urls, meta = _run_main(
        tmp_path,
        monkeypatch,
        "robinhood",
        [("200", BLOCKSCOUT_UNVERIFIED), ("404", {"error": "not found"})],
        api_key="",
    )
    assert exit_code == 1
    assert len(urls) == 2
    assert not any("etherscan" in u for u in urls)
    assert meta["verified"] is False


def test_unverified_everywhere_exits_nonzero_with_primary_meta(tmp_path, monkeypatch):
    exit_code, urls, meta = _run_main(
        tmp_path,
        monkeypatch,
        "base",
        [("200", ETHERSCAN_UNVERIFIED), ("404", {"error": "not found"})],
    )
    assert exit_code == 1
    assert len(urls) == 2
    assert meta["verified"] is False
    assert "verifiedOn" not in meta


def test_fallback_verified_even_when_chain_explorer_is_down(tmp_path, monkeypatch):
    replies = [("503", {})] * 5 + [("200", SOURCIFY_VERIFIED)]
    exit_code, urls, meta = _run_main(tmp_path, monkeypatch, "robinhood", replies)
    assert exit_code == 0
    assert meta["verifiedOn"] == "sourcify"


def test_etherscan_fallback_error_string_is_no_verdict(tmp_path, monkeypatch):
    etherscan_error = {"status": "0", "message": "NOTOK", "result": "Missing or unsupported chainid parameter"}
    exit_code, urls, meta = _run_main(
        tmp_path,
        monkeypatch,
        "robinhood",
        [("200", BLOCKSCOUT_UNVERIFIED), ("404", {"error": "not found"}), ("200", etherscan_error)],
    )
    assert exit_code == 1
    assert len(urls) == 3
    assert meta["verified"] is False
    assert "verifiedOn" not in meta


def test_chain_explorer_down_and_no_fallback_verified_is_transient(tmp_path, monkeypatch):
    replies = [("503", {})] * 5 + [("404", {"error": "not found"}), ("200", ETHERSCAN_UNVERIFIED)]
    exit_code, urls, meta = _run_main(tmp_path, monkeypatch, "robinhood", replies)
    assert exit_code == 1
    assert meta is None
