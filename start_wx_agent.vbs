Set ws = CreateObject("WScript.Shell")
ws.CurrentDirectory = "D:\Tools\wechat-bridge"
ws.Run """D:\Tools\wechat-bridge\.venv\Scripts\pythonw.exe"" wx_agent.py", 0, False
