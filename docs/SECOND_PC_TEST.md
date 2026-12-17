# Test on a second PC

For a friend with their own Windows PC, about 20 minutes plus one check the next day. Nothing real is bought or sold.

This version does not use Grok Bot. The app's own simple rules decide.

You need 64-bit Windows 10 or 11, best without Python or Node.js. Do not turn trading on. Write down what
happens at each step. Hide balances in screenshots and never send anyone your key file.

| # | Do this | It should |
|---|---|---|
| 1 | Open `gtrade-Setup.exe`. | Windows may say it does not recognise the app. Note the exact words. "More info", then "Run anyway" continues. If there is no such button, or Windows or your antivirus blocks it, stop and report that. Do not turn protection off. |
| 2 | Leave "Start with Windows" ticked and press Install. | Finish in under a minute with no administrator prompt, then open a page in your browser. |
| 3 | Look at the page. | Say PAPER and "Showing sample coins, not yours". A balance appears within a minute and there is no red error. |
| 4 | Optional, with your own Coinbase: follow the Coinbase steps under Connections. Turn on **View** only, with Trade and Transfer off. | Say "connected, view only" and show your own coins. Delete the downloaded key file afterwards. |
| 5 | Right-click the icon next to the clock, choose Quit, then open gtrade from the Start menu. | Show the same connection and history as before. |
| 6 | Restart the PC. | Start by itself. The icon is next to the clock and the page opens from it. |
| 7 | Run the same Setup again and press Update. | Keep everything. |
| 8 | Leave it overnight, with the PC awake. | Still be running, with no error on the page and a recent last update. |
| 9 | Windows Settings, Apps, gtrade, Uninstall. Leave the box unticked. | Say where the history was kept. The icon, the Start menu entry and the page are gone. |
| 10 | Install again, then uninstall with the box ticked. | Leave no `gtrade` folder in `%LOCALAPPDATA%`. |
| 11 | If you made a Coinbase key, delete it on Coinbase. | |

Send back: Windows version (Settings, System, About), your antivirus if it is not Microsoft's, whether Python or Node.js was already
installed, and the result of each step. If something failed, send `desk.log` from `%LOCALAPPDATA%\gtrade`. Read it first: it lists your
coins and their value.
