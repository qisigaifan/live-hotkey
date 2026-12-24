# Third-Party Notices / 第三方组件声明

本项目源码仓库包含或发布的二进制中包含以下第三方组件，其版权归各自作者所有：

## TinyCC (Tiny C Compiler)
- 位置：`vendor/tcc/`
- 版权：Copyright (C) 2001-2024 Fabrice Bellard 及 TinyCC 贡献者
- 许可证：GNU Lesser General Public License v2.1（LGPL-2.1）
- 许可全文：见 `vendor/tcc/COPYING`
- 用途：仅在需要重新编译视频号插件 `plugins/fl_control.c` 时使用，不是运行本软件的必要依赖。
- 官网：https://www.tinycc.org/ ，源码：https://github.com/TinyCC/tinycc

## PyInstaller / Python 运行时（仅发布的 exe）
- `dist/` 中的可执行文件通过 GitHub Releases 发布，由 PyInstaller 打包生成。
- PyInstaller：GPL-2.0 附 bootloader 例外条款（https://pyinstaller.org/ ）。
- 打包内含 Python 运行时，Python 以 PSF License 发布（https://docs.python.org/3/license.html ）。

## 未包含的第三方组件
- 本仓库**不包含**视频号 / 快手 / 小红书直播助手的客户端文件、图标、商标或任何平台素材。
- 开发调试时使用过的 Microsoft Process Monitor（Sysinternals）**未包含**在仓库中（已通过 `.gitignore` 排除）。
