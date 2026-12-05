Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = "D:\Tools\wechat-bridge"
ws.Run """D:\Tools\wechat-bridge\.venv\Scripts\pythonw.exe"" cmd_bot_supervisor.py", 0, False
