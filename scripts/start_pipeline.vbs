' 抖音知识库流水线 - 独立启动器（隐藏窗口）
' 由「启动」文件夹在登录时调用；进程脱离任何 AI 会话，崩溃由 watchdog 接管。
Option Explicit
Dim shell, root
Set shell = CreateObject("WScript.Shell")
root = "D:\douyin-knowledge"
shell.CurrentDirectory = root
' 0 = 隐藏窗口，False = 不等待返回
shell.Run """" & root & "\scripts\pipeline_daemon.cmd""", 0, False
