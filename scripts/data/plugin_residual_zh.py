"""R309：Obsidian 侧边栏与插件命令残留英文定点汉化字典。

只替换显示文案（tooltip / 命令名 / 视图标题 / 设置说明），
绝不触碰枚举值、配置键、单元格示例（Budget!A1:C4）与公式语法。
键为插件目录名，值为 {英文显示字面量: 中文}。
"""

RESIDUAL_UI_ZH = {
    "chinese-plugin-market": {
        "Running...": "运行中…",
    },
    "ingot": {
        "Ingot: linked cells": "表格数据助手：已链接单元格",
        "Show linked cells": "显示已链接单元格",
        "New spreadsheet": "新建电子表格",
        "Show formula graph": "显示公式关系图",
        "Trace selected cell": "追踪当前单元格",
        "Update links to other workbooks": "更新到其他工作簿的链接",
        "Convert CSV, .ods or .xls file to .xlsx": "将 CSV、.ods 或 .xls 文件转换为 .xlsx",
        "Set, change or remove the workbook": "设置、更换或移除工作簿",
        "The regions": "区域",
        "Show each point": "显示每个数据点",
    },
    "obsidian-icon-folder": {
        "Set icon for file": "为文件设置图标",
        "Check in the background on every load of Obsidian, if icons are missing and it will try to add them to the specific icon pack.":
            "每次启动 Obsidian 时在后台检查缺失图标，并尝试重新添加到指定图标包。",
        "Toggles whether to set the icon based on the frontmatter property `icon`.":
            "控制是否根据属性区 `icon` 字段设置图标。",
        "Toggles whether you are able to add and see icons in your notes and editor (e.g., ability to have :LiSofa: as an icon in your notes).":
            "控制是否可在笔记与编辑器中添加并查看图标（例如将 :LiSofa: 显示为笔记中的图标）。",
    },
    "notebook-navigator": {
        'ViewName:"Calendar"': 'ViewName:"日历"',
        'folderNoteSidebarViewName:"Folder note"': 'folderNoteSidebarViewName:"文件夹笔记"',
        'revealInNavigator:"Reveal in Notebook Navigator"':
            'revealInNavigator:"在笔记本导航器中定位"',
    },
}
