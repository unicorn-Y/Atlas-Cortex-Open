Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
root = fso.GetAbsolutePathName(dir & "\..\..")
electron = root & "\node_modules\electron\dist\electron.exe"
WshShell.Run """" & electron & """ """ & dir & """", 0, False
