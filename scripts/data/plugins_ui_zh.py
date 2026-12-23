"""无中文支持插件的设置面板汉化映射（R296，2026-12-23）。

仅覆盖确认无内置中文的 3 个插件：Iconize、Table Pagination、Pseudo Mica。
键为 main.js 中的显示文案字面量，值为简体中文；不动枚举值、命令 ID 与配置键。
"""

PLUGIN_UI_ZH = {
    "obsidian-icon-folder": {
        "Add a custom icon pack.": "添加自定义图标包。",
        "Add a predefined icon pack that is officially supported.": "添加官方支持的预置图标包。",
        "Add an icon": "添加图标",
        "Add custom icon pack": "添加自定义图标包",
        "Add icon pack": "添加图标包",
        "Add icon rule": "添加图标规则",
        "Add predefined icon pack": "添加预置图标包",
        "Browse icon packs": "浏览图标包",
        "Change color of icon": "更改图标颜色",
        "Change icon": "更改图标",
        "Change the color of the displayed icons.": "更改所显示图标的颜色。",
        "Change the default icon packs folder path.": "更改默认图标包文件夹路径。",
        "Change the font size of the displayed icons.": "更改所显示图标的字体大小。",
        "Change the icon identifier used in notes.": "更改笔记中使用的图标标识符。",
        "Change the limit for the recently used icons displayed in the icon selection modal.":
            "更改图标选择窗口中最近使用图标的显示数量上限。",
        "Change the margin of the icons.": "更改图标外边距。",
        "Change the style of your emojis.": "更改表情符号样式。",
        "Choose icon": "选择图标",
        "Default": "默认",
        "Deprioritize the custom rule": "降低自定义规则优先级",
        "EXPERIMENTAL: Use internal plugins": "实验性：使用内置插件",
        "Edit the custom rule": "编辑自定义规则",
        "Emoji style": "表情符号样式",
        "Extra margin (in pixels)": "额外边距（像素）",
        "Frontmatter icon color field name": "属性区图标颜色字段名",
        "Frontmatter icon field name": "属性区图标字段名",
        "Icon color": "图标颜色",
        "Icon font size (in pixels)": "图标字号（像素）",
        "Icon identifier": "图标标识符",
        "Icon packs folder path": "图标包文件夹路径",
        "Icons background check": "图标背景检测",
        "Prioritize the custom rule": "提高自定义规则优先级",
        "Recently used icons limit": "最近使用图标数量上限",
        "Refresh": "刷新",
        "Refresh icons from frontmatter": "从属性区刷新图标",
        "Remove icon": "移除图标",
        "Remove the custom rule": "删除自定义规则",
        "Remove the icon pack": "删除图标包",
        "Reset": "重置",
        "Restore default": "恢复默认",
        "Save": "保存",
        "Save Changes": "保存更改",
        "Set color to the default one": "恢复默认颜色",
        "Sets the name of the frontmatter field which contains the icon color.":
            "设置存放图标颜色的属性字段名。",
        "Sets the name of the frontmatter field which contains the icon.":
            "设置存放图标的属性字段名。",
        "Toggle Debug Mode": "切换调试模式",
        "Toggle debug mode to see more detailed logs in the console. Do not touch this unless you know what you are doing.":
            "开启调试模式可在控制台查看详细日志。不熟悉请勿开启。",
        "Toggle icon in tabs": "在标签页显示图标",
        "Toggle icon in title": "在标题显示图标",
        "Toggle icons in links": "在链接中显示图标",
        "Toggle icons while editing notes": "编辑笔记时显示图标",
        "Toggles the visibility of an icon above the title of a file.":
            "控制是否在文件标题上方显示图标。",
        "Toggles the visibility of an icon for a file in the tab bar.":
            "控制是否在标签栏显示文件图标。",
        "Toggles whether to try to add icons to the bookmark and outline internal plugins.":
            "控制是否为书签与大纲内置插件添加图标。",
        "Toggles whether you are able to see icons in the links to other notes":
            "控制是否在其他笔记的链接中显示图标",
        "Try to fix icon pack": "尝试修复图标包",
        "Use icon in frontmatter": "使用属性区中的图标",
        "Will add the icon based on the defined rule (as a plain string or in regex format).":
            "按设定规则添加图标（纯文本或正则表达式）。",
        "Your icon pack name": "你的图标包名称",
        "Native": "原生",
        "Twemoji": "Twemoji 表情",
        "regex or simple string": "正则表达式或普通文本",
    },
    "table-pagination": {
        "Page size": "每页行数",
        "A table is paged only when it has more body rows than this.":
            "仅当表格正文行数超过此值时才分页。",
        "Row threshold": "触发分页阈值",
        "Live Preview": "实时预览",
        "Page big tables in Live Preview. The pager has an Edit table button that hands the table back to the table editor.":
            "在实时预览中对大表格分页。分页条带「编辑表格」按钮，可交回表格编辑器。",
        "Reading view": "阅读视图",
        "Page big tables in Reading view.": "在阅读视图中对大表格分页。",
        "Commands and menus": "命令与菜单",
        "Manage settings": "管理设置",
        "Open demo vault": "打开演示库",
        "Report a bug": "反馈问题",
        "Updates": "更新",
        "Export to clipboard": "导出到剪贴板",
        "Import from clipboard": "从剪贴板导入",
        "Reset": "重置",
        "Copy the settings": "复制设置",
        "Import the settings?": "导入设置？",
        "The settings were copied to the clipboard.": "设置已复制到剪贴板。",
        "The settings were imported.": "设置已导入。",
        "The settings could not be copied to your clipboard. Copy the text below.":
            "无法复制到剪贴板，请手动复制下方文本。",
        "Reset every setting to its default, or copy the settings to the clip\\\nboard as JSON and import them back, on this device or another one. The settings in use are kept as a recovery copy on this device before a reset or an import.":
            "将所有设置恢复默认，或复制为 JSON 后在本机或其他设备导入。重置或导入前会在本机保留一份恢复副本。",
        "Replace every setting with the ones in the clipboard? A setting the clipboard lacks is reset to its default.":
            "用剪贴板中的设置替换全部设置？剪贴板未包含的设置将恢复默认。",
        "Unlock": "解锁",
        "Unlock note?": "解锁笔记？",
        "Locked by": "锁定来源",
        "This note is locked while an operation is in progress.": "操作进行中，此笔记已锁定。",
    },
    "pseudo-mica": {
        "Change material": "更换窗口材质",
        "Change vibrancy": "更换通透效果",
        "Select material...": "选择窗口材质…",
        "Select vibrancy...": "选择通透效果…",
        "Mica": "云母",
        "Mica Alt": "云母变体",
        "Acrylic": "亚克力",
        "Titlebar": "标题栏",
        "Selection": "选中区",
        "Menu": "菜单",
        "Popover": "浮层",
        "Sidebar": "侧栏",
        "Header": "头部",
        "Sheet": "工作表",
        "Window": "窗口",
        "HUD": "悬浮面板",
        "Fullscreen UI": "全屏界面",
        "Tooltip": "提示气泡",
        "Content": "内容",
        "Under Window": "窗口下方",
        "Under Page": "页面下方",
    },
}

# 禁止替换的枚举值 / 配置键（防止破坏功能）
PROTECT = {"native", "twemoji", "mica", "tabbed", "acrylic", "titlebar", "selection",
           "menu", "popover", "sidebar", "header", "sheet", "window", "hud",
           "fullscreen-ui", "tooltip", "content", "under-window", "under-page"}
