"""Obsidian 已安装插件列表（设置 → 第三方插件）名称与描述汉化字典（R308）。

仅覆盖 manifest.json 的 name / description 显示字段；不动 id、version、
author、main、isDesktopOnly 等任何功能字段。键为插件目录名。
"""

PLUGIN_MANIFEST_ZH = {
    "chinese-plugin-market": {
        "name": "中文插件市场",
        "description": "面向中文用户的社区插件搜索工具：输入关键词即可检索并展示翻译后的插件卡片，支持 AI 语义、名称与作者搜索；默认不加载列表，搜索时按需加载。",
    },
    "gogoga-image": {
        "description": "为 Markdown 图片提供排版、编辑与整理能力：对齐、文字环绕、添加图注、并排排列、裁剪、标注、粘贴命名与压缩、下载网络图片、清理未使用图片；文件始终保持纯 Markdown 图片语法。",
    },
    "gogoga-table": {
        "description": "为 Markdown 提供 Notion 风格表格：点击单元格即可编辑、调整列宽、为单元格着色；文件始终保持纯 Markdown 表格格式。",
    },
    "ingot": {
        "description": "打开、编辑并格式化 Excel（.xlsx）、CSV 与 TSV 表格，支持实时公式与图表以及公式关系追踪；可编辑 .ods 文件、查看 .xls 文件，在笔记中链接单元格并显示实时单元格值与表格。",
    },
    "notebook-navigator": {
        "description": "用清爽的双栏界面替换默认文件浏览器，支持文件夹树、标签浏览、文件预览、键盘导航、拖放、置顶笔记以及可自定义的显示选项。",
    },
    "obsidian-contextual-typography": {
        "name": "上下文排版",
        "description": "在阅读视图中为所有包含子元素标签名的顶层 div 添加 data-tag-name 属性，以便按上下文设置排版样式。",
    },
    "obsidian-icon-folder": {
        "description": "为 Obsidian 中的文件、文件夹、文本等任意对象添加图标。",
    },
    "obsidian-style-settings": {
        "description": "提供可视化控件，用于调整主题、插件与代码片段的 CSS 变量。",
    },
    "pretty-properties": {
        "description": "改变笔记属性区的显示方式：添加颜色、自定义格式与额外元素，或隐藏未使用的属性；还可为笔记添加横幅、图标、封面等装饰图片。",
    },
    "pseudo-mica": {
        "description": "在 Windows 与 macOS 上自定义半透明窗口效果。",
    },
    "supercharged-links-obsidian": {
        "description": "为链接添加属性与菜单选项，并自定义链接样式！",
    },
    "table-pagination": {
        "description": "在阅读视图与实时预览中对大 Markdown 表格分页，让包含大表格的笔记打开更快。",
    },
    "wechat-obsync": {
        "description": "从微信小程序同步公众号文章与文件。",
    },
}
