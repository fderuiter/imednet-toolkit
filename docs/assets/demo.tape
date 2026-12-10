# Declarative Charm VHS tape for recording an offline imednet CLI demo.
# Run locally or in CI with: vhs docs/assets/demo.tape
Output docs/assets/cli-demo.gif

Set Shell "bash"
Set FontFamily "Menlo"
Set FontSize 15
Set Width 1200
Set Height 640
Set Padding 20
Set Theme "GitHub Dark"

Type "imednet --help"
Enter
Sleep 2s

Type "imednet --simulation --no-interactive studies list"
Enter
Sleep 2.5s

Type "imednet --simulation --no-interactive subjects list --study-key DEMO-STUDY"
Enter
Sleep 2.5s

Type "imednet --simulation --no-interactive records list --study-key DEMO-STUDY"
Enter
Sleep 3s
