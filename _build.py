import PyInstaller.__main__
PyInstaller.__main__.run(["--noconfirm","--onefile","--noconsole","--name","app-1","--runtime-hook","_rt_hook.py","--collect-all","customtkinter","app (1).py"])
