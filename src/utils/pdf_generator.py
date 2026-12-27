#!/usr/bin/env python3
"""
专业投研研报 PDF 导出引擎 (src/utils/pdf_generator.py)
基于 WeasyPrint + Markdown 构建符合顶级买方/卖方机构视觉规范的出版级排版：
- 支持 A4 双面/单面分页规范、页眉页脚与动态页码 (Page X of Y)
- 原生渲染 Noto Sans CJK SC 中文字体，杜绝字符截断与乱码
- 美化元数据信息卡、杜邦指标拆解表、双视角风控指引与量价走势图表
"""

import os
import re
import markdown
from pathlib import Path
from typing import Optional

PDF_CSS_TEMPLATE = """
@page {
    size: A4 portrait;
    margin: 20mm 15mm 20mm 15mm;
    @top-left {
        content: "MetricLens 智能投研系统 · 诊断报告";
        font-family: "Noto Sans CJK SC", "Source Han Sans SC", sans-serif;
        font-size: 8pt;
        color: #718096;
        border-bottom: 0.5pt solid #e2e8f0;
        padding-bottom: 4px;
    }
    @top-right {
        content: "上交所课题二标准 · 中证800底层认证";
        font-family: "Noto Sans CJK SC", "Source Han Sans SC", sans-serif;
        font-size: 8pt;
        color: #718096;
        border-bottom: 0.5pt solid #e2e8f0;
        padding-bottom: 4px;
    }
    @bottom-left {
        content: "本报告基于公开披露与程序计算的行情、财务数据，不构成任何投资建议或收益承诺";
        font-family: "Noto Sans CJK SC", "Source Han Sans SC", sans-serif;
        font-size: 7.5pt;
        color: #a0aec0;
        border-top: 0.5pt solid #e2e8f0;
        padding-top: 4px;
    }
    @bottom-right {
        content: "第 " counter(page) " 页 / 共 " counter(pages) " 页";
        font-family: "Noto Sans CJK SC", "Source Han Sans SC", sans-serif;
        font-size: 8pt;
        color: #718096;
        border-top: 0.5pt solid #e2e8f0;
        padding-top: 4px;
    }
}

body {
    font-family: "Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", sans-serif;
    font-size: 9.5pt;
    line-height: 1.65;
    color: #2d3748;
    background-color: #ffffff;
}

h1 {
    font-size: 17pt;
    font-weight: 700;
    color: #1a365d;
    text-align: center;
    margin-top: 5mm;
    margin-bottom: 6mm;
    letter-spacing: 0.5px;
    border-bottom: 2pt solid #2b6cb0;
    padding-bottom: 4mm;
}

h2 {
    font-size: 12pt;
    font-weight: 700;
    color: #2b6cb0;
    margin-top: 6mm;
    margin-bottom: 3mm;
    border-left: 3.5pt solid #3182ce;
    padding-left: 3mm;
    page-break-after: avoid;
    break-after: avoid;
}

h3 {
    font-size: 10.5pt;
    font-weight: 600;
    color: #2c5282;
    margin-top: 4mm;
    margin-bottom: 2mm;
    page-break-after: avoid;
    break-after: avoid;
}

blockquote {
    background-color: #f7fafc;
    border-left: 3pt solid #4299e1;
    margin: 4mm 0;
    padding: 3mm 4mm;
    font-size: 8.8pt;
    color: #4a5568;
    border-radius: 0 4px 4px 0;
}

blockquote p {
    margin: 1.5mm 0;
}

p {
    margin: 2mm 0;
    text-align: justify;
}

ul, ol {
    margin: 2mm 0;
    padding-left: 5mm;
}

li {
    margin: 1.5mm 0;
}

strong {
    color: #1a202c;
    font-weight: 600;
}

code {
    font-family: "Courier New", Courier, monospace;
    font-size: 8.8pt;
    background-color: #edf2f7;
    color: #805ad5;
    padding: 1px 4px;
    border-radius: 3px;
}

hr {
    border: none;
    border-top: 0.5pt solid #e2e8f0;
    margin: 5mm 0;
}

table {
    width: 100%;
    border-collapse: collapse;
    margin: 4mm 0;
    font-size: 8.5pt;
}

th, td {
    border: 0.5pt solid #cbd5e0;
    padding: 2mm 3mm;
    text-align: left;
}

th {
    background-color: #edf2f7;
    color: #2d3748;
    font-weight: 600;
}

tr:nth-child(even) {
    background-color: #f7fafc;
}

img {
    max-width: 95%;
    height: auto;
    display: block;
    margin: 4mm auto;
    border: 0.5pt solid #e2e8f0;
    border-radius: 4px;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.05);
}

.disclaimer-box {
    margin-top: 6mm;
    padding: 3mm 4mm;
    background-color: #fffaf0;
    border: 0.5pt solid #feebc8;
    border-left: 3pt solid #dd6b20;
    font-size: 8pt;
    color: #7b341e;
    border-radius: 3px;
}
"""

def convert_markdown_to_pdf(
    md_content: str, 
    output_pdf_path: str, 
    base_dir: Optional[str] = None
) -> str:
    """
    将 Markdown 研报高保真渲染为专业机构级 PDF 文件
    """
    try:
        from weasyprint import HTML
    except ImportError:
        raise ImportError("WeasyPrint is required for PDF generation. Install with 'pip install weasyprint'")

    # 1. 转换 Markdown 为 HTML（开启表格、代码块等扩展）
    html_body = markdown.markdown(
        md_content,
        extensions=['tables', 'fenced_code', 'nl2br', 'sane_lists']
    )

    # 2. 包装完整 HTML 骨架
    full_html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <title>MetricLens 智能投研报告</title>
    <style>
{PDF_CSS_TEMPLATE}
    </style>
</head>
<body>
{html_body}
</body>
</html>
"""

    # 3. 确定资源寻址基准目录（保证走势图表可正确载入）
    if base_dir is None:
        base_dir = os.path.dirname(os.path.abspath(output_pdf_path))

    # 4. 驱动 WeasyPrint 渲染 PDF
    os.makedirs(os.path.dirname(os.path.abspath(output_pdf_path)), exist_ok=True)
    HTML(string=full_html, base_url=base_dir).write_pdf(output_pdf_path)

    return output_pdf_path

