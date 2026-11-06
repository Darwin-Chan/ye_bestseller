# 销量分析测试模式 EXE

双击 `dist/bestseller_analysis_fixture.exe` 启动销量分析测试窗口。它是独立测试启动壳，不是正式分析入口；只启动项目根目录的 `fixture_analyze.py`，不会回退到正式程序。

EXE 必须放在项目的 `dist/` 目录，且依赖同一项目的源码、本机 Python 和已安装的依赖（包括 `pywebview`），以及默认的 `.scratch/tool-output/sku-ui-test-fixture-20261101/` 数据包。EXE 不含这些内容，不能单独复制到其他机器运行。测试壳日志位于 `.scratch/logs/fixture-launcher/`。

重建：在项目根目录运行 `python tools/build_fixture_exe.py`。构建会验证 EXE 没有打包项目代码并执行启动壳自检。该测试壳不包含在正式三程序发布包中。

需要指定其他 fixture 或使用仅服务模式时，请直接运行 `python fixture_analyze.py --fixture <目录>` 或 `python fixture_analyze.py --serve`；EXE 不转发这些参数。
