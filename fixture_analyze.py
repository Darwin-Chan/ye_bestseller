"""Standalone GUI/server launcher for the sales-analysis fixture mode."""
from __future__ import annotations

import argparse
import logging
import sys
import threading
from pathlib import Path

from bestseller_monitor.analysis_http import create_server
from bestseller_monitor.fixture import FixtureValidationError, load_fixture
from bestseller_monitor.fixture_analysis import FixtureAnalysisService

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_FIXTURE = PROJECT_ROOT / ".scratch" / "tool-output" / "sku-ui-test-fixture-20261101"
WINDOW_TITLE = "畅销品监控 · 销量分析 · 测试数据"
log = logging.getLogger(__name__)


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="启动销量分析页面专用 fixture 测试模式")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE,
                        help="只读 fixture 数据包目录")
    parser.add_argument("--serve", action="store_true", help="只启动本地 HTTP 服务")
    return parser.parse_args(argv)


def _serve(server):
    print(f"http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def _open_window(server):
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError(f"测试 GUI 需要 pywebview：{exc}") from None
    url = f"http://127.0.0.1:{server.server_port}"
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        webview.create_window(WINDOW_TITLE, url, width=1280, height=900)
        webview.start()
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args(argv)
    try:
        bundle = load_fixture(args.fixture)
        service = FixtureAnalysisService(bundle)
        server = create_server(service)
    except (FixtureValidationError, OSError, ValueError) as exc:
        print(f"测试 fixture 启动失败：{exc}", file=sys.stderr)
        return 2
    if args.serve:
        _serve(server)
    else:
        try:
            _open_window(server)
        except RuntimeError as exc:
            server.server_close()
            print(str(exc), file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
