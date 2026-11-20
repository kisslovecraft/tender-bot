Option Explicit

' Run a command with a hidden console window.
' Usage: wscript.exe //nologo hidden_run.vbs "C:\path\script.bat"

Dim shell, cmd, i
If WScript.Arguments.Count = 0 Then
    WScript.Quit 1
End If

cmd = Quote(WScript.Arguments(0))
For i = 1 To WScript.Arguments.Count - 1
    cmd = cmd & " " & Quote(WScript.Arguments(i))
Next

Set shell = CreateObject("WScript.Shell")
' 0 = hidden window, True = wait for the command to finish.
shell.Run cmd, 0, True

Function Quote(value)
    Quote = Chr(34) & value & Chr(34)
End Function
