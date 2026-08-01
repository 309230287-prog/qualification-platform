# 资质整理平台

Windows 本地资质文件处理平台，当前版本为 `0.1.21`。

## 主要功能

- 批量合并产品文件夹中的 PDF 和图片
- PDF 空密码与 Poppler 兼容处理
- 删除确认的空白页，统一为竖版 A4
- 电子章管理、等比例盖章、失败重试
- 合并完成与已盖章文件分级归档
- 资质模糊搜索、Excel 批量匹配与 ZIP 导出
- OCR 有效期识别、临期预警、过期隔离
- 本地缓存、局域网资料库和企业微信微盘协同
- Windows 标准安装包构建与升级保护

## 技术栈

- Python 3.11
- FastAPI
- PyMuPDF / pypdf / Poppler
- RapidOCR ONNX Runtime
- SQLite
- HTML / CSS / JavaScript
- PyInstaller / Inno Setup

## 安全说明

源码仓库不包含真实资质文件、电子章、工作区、归档、数据库、运行日志、OCR 缓存或安装包。电子章需在本地平台中通过“印章管理”添加。

详细需求、技术方案和任务记录见 [docs](docs/00-文档索引.md)。
