/* QSwap UI language: English (en) and Chinese (zh). */
const I18N = (() => {
  const STORE = "qswap.lang";
  const ZH = {
    "QSC ↔ USDC / USDT atomic swap": "QSC ↔ USDC / USDT 原子交换",
    "QSwap · QSC ↔ USDC / USDT atomic swap": "QSwap · QSC ↔ USDC / USDT 原子交换",
    "Swap": "兑换",
    "Maker desk": "做市台",
    "History": "历史",
    "Log out": "退出登录",
    "connecting…": "连接中…",
    "offline": "离线",
    "Nodes connected": "节点已连接",
    "Language": "语言",

    "USDC / USDT → QSC": "USDC / USDT → QSC",
    "QSC → USDC / USDT": "QSC → USDC / USDT",
    "Ethereum wallet": "以太坊钱包",
    "App wallet": "应用钱包",
    "Browser wallet": "浏览器钱包",
    "You send": "你发送",
    "Balance": "余额",
    "Max": "最大",
    "Amount to send": "发送数量",
    "Asset to send": "发送资产",
    "You receive": "你收到",
    "Amount to receive": "收到数量",
    "Asset to receive": "接收资产",
    "Enter an amount to get a quote.": "输入数量以获取报价。",
    "Enter a positive number.": "请输入正数。",
    "Start swap": "开始兑换",
    "Starting swap…": "正在开始兑换…",
    "Taker": "吃单方",
    "Maker": "做市方",
    "You": "你",
    "You (taker)": "你（吃单方）",

    "Quote": "报价",
    "Fixed prices in USDC/USDT per 1 QSC. The user buys QSC at the buy price and sells QSC at the sell price.":
      "以每 1 QSC 多少 USDC/USDT 计价的固定价格。用户在买入价买入 QSC，在卖出价卖出 QSC。",
    "USDC buy price": "USDC 买入价",
    "USDC sell price": "USDC 卖出价",
    "USDT buy price": "USDT 买入价",
    "USDT sell price": "USDT 卖出价",
    "Token contracts": "代币合约",
    "Min QSC": "最小 QSC",
    "Max QSC": "最大 QSC",
    "Auto-accept new orders and settle automatically": "自动接受新订单并自动结算",
    "Save quote": "保存报价",
    "Wallets": "钱包",
    "Local app wallets. Keys stay on this computer.": "本地应用钱包。密钥保存在这台电脑上。",
    "Fund test wallets": "给测试钱包充值",
    "Funding…": "充值中…",
    "Orders waiting for the maker and open maker positions.": "等待做市方处理的订单和进行中的做市仓位。",
    "Incoming orders": "新订单",
    "No open orders.": "没有未处理的订单。",
    "Maker positions": "做市仓位",
    "No open maker positions.": "没有进行中的做市仓位。",
    "Auto-settling": "自动结算中",
    "Manual settle": "手动结算",
    "Settle": "结算",
    "Accept & lock {asset}": "接受并锁定 {asset}",
    "Working…": "处理中…",
    "Order accepted. Funds locked.": "订单已接受，资金已锁定。",
    "Maker settled.": "做市方已结算。",
    "Quote saved.": "报价已保存。",
    "Settings saved.": "设置已保存。",
    "Test wallets funded.": "测试钱包已充值。",

    "Swap history": "兑换历史",
    "All swaps made with this app. Click a row to open it.": "用此应用进行的所有兑换。点击一行可打开它。",
    "Started": "开始时间",
    "Pair": "交易对",
    "Amounts": "数量",
    "Status": "状态",
    "Swap ID": "兑换 ID",
    "No swaps yet.": "还没有兑换。",

    "Sign in with QSC wallet": "用 QSC 钱包登录",
    "Your QSC wallet stays in this browser. You sign in with its key.": "你的 QSC 钱包保存在此浏览器中。你用它签名登录。",
    "Browser Ethereum wallet": "浏览器以太坊钱包",
    "Close": "关闭",

    "The browser wallet library did not load. Reload the page and try again.":
      "浏览器钱包库未加载。请刷新页面后重试。",
    "The browser wallet library did not load. Check your connection and reload.":
      "浏览器钱包库未加载。请检查网络并刷新页面。",
    "Connected wallet": "已连接钱包",
    "Browser wallet, encrypted with your password": "浏览器钱包，用你的密码加密",
    "Export keystore": "导出密钥库",
    "Lock": "锁定",
    "Remove wallet": "移除钱包",
    "Disconnect": "断开连接",
    "Unlock the wallet saved in this browser": "解锁保存在此浏览器中的钱包",
    "Wallet password": "钱包密码",
    "Unlock": "解锁",
    "Or use another wallet": "或使用其他钱包",
    "Choose an Ethereum wallet": "选择以太坊钱包",
    "On a computer, use MetaMask in Chrome. On a phone, use the MetaMask or Coinbase Wallet app.":
      "在电脑上，请使用 Chrome 浏览器中的 MetaMask 钱包。在手机上，请使用 MetaMask 或 Coinbase Wallet 应用。",
    "Open in MetaMask": "在 MetaMask 中打开",
    "Choose a wallet app to open QSwap on this phone.": "选择用于在此手机上打开 QSwap 的钱包应用。",
    "Checking for MetaMask…": "正在检查 MetaMask……",
    "Checking for MetaMask or Coinbase Wallet…": "正在检查 MetaMask 或 Coinbase Wallet……",
    "Connect your MetaMask in this browser.": "在此浏览器中连接你的 MetaMask。",
    "Opening MetaMask… If nothing opens, install MetaMask first.": "正在打开 MetaMask……如果没有打开，请先安装 MetaMask。",
    "MetaMask and Coinbase Wallet are not installed. Sign in with your QSC wallet in this browser.": "未安装 MetaMask 和 Coinbase Wallet。请在此浏览器中用 QSC 钱包登录。",
    "MetaMask and Coinbase Wallet are not installed. Install one to connect an Ethereum wallet on this phone.": "未安装 MetaMask 和 Coinbase Wallet。请安装其中一个，以在此手机上连接以太坊钱包。",
    "The MetaMask and Coinbase Wallet app links do not work on a bare IP address. Open this site by its domain name on your phone.": "MetaMask 和 Coinbase Wallet 应用链接在纯 IP 地址上无法使用。请在手机上通过域名打开本站。",
    "QSwap opens inside the MetaMask or Coinbase Wallet app on this phone. Log in with your QSC wallet there once. If the app does not open, install MetaMask or Coinbase Wallet first.": "QSwap 会在此手机的 MetaMask 或 Coinbase Wallet 应用内打开。在那里用你的 QSC 钱包登录一次。如果应用没有打开，请先安装 MetaMask 或 Coinbase Wallet。",
    "Connect MetaMask": "连接 MetaMask",
    "MetaMask is not installed in this browser.": "此浏览器未安装 MetaMask。",
    "Connect Coinbase Wallet": "连接 Coinbase Wallet",
    "Connect to the Coinbase Wallet app on this phone. This page stays in your browser.": "连接此手机上的 Coinbase Wallet 应用。页面仍留在浏览器中。",
    "Open in Coinbase Wallet": "在 Coinbase Wallet 中打开",
    "QSwap opens inside the Coinbase Wallet app on this phone. Log in with your QSC wallet there once. If the app does not open, install Coinbase Wallet first.": "QSwap 会在此手机的 Coinbase Wallet 应用内打开。在那里用你的 QSC 钱包登录一次。如果应用没有打开，请先安装 Coinbase Wallet。",
    "Opening Coinbase Wallet… If nothing opens, install Coinbase Wallet first.": "正在打开 Coinbase Wallet……如果没有打开，请先安装 Coinbase Wallet。",
    "QSwap checks for Coinbase Wallet on this phone.": "QSwap 会检查此手机是否安装了 Coinbase Wallet。",
    "Continue in this browser": "在此浏览器中继续",
    "Checking for Coinbase Wallet…": "正在检查 Coinbase Wallet……",
    "Coinbase Wallet is not installed. Sign in with your QSC wallet in this browser.": "未安装 Coinbase Wallet。请在此浏览器中用 QSC 钱包登录。",
    "Coinbase Wallet is not installed. Install Coinbase Wallet to connect an Ethereum wallet on this phone.": "未安装 Coinbase Wallet。请安装 Coinbase Wallet 以在此手机上连接以太坊钱包。",
    "The Coinbase Wallet app link does not work on a bare IP address. Open this site by its domain name on your phone.": "Coinbase Wallet 应用链接在纯 IP 地址上无法使用。请在手机上通过域名打开本站。",
    "Connect your Coinbase Wallet in this browser.": "在此浏览器中连接你的 Coinbase Wallet。",
    "Approve the connection in the Coinbase Wallet app, then return to this browser.": "请在 Coinbase Wallet 应用中确认连接，然后返回此浏览器。",
    "Connection rejected in Coinbase Wallet.": "Coinbase Wallet 拒绝了连接。",
    "Could not connect Coinbase Wallet.": "无法连接 Coinbase Wallet。",
    "Coinbase Wallet library did not load.": "Coinbase Wallet 库未加载。",
    "The Coinbase Wallet app link does not work on a bare IP address. Use the browser wallet below.": "Coinbase Wallet 应用链接在纯 IP 地址上不可用。请使用下方的浏览器钱包。",
    "Create a new browser wallet (encrypted with a password)": "创建新的浏览器钱包（用密码加密）",
    "New password (at least 8 characters)": "新密码（至少 8 个字符）",
    "Repeat password": "重复密码",
    "Create wallet": "创建钱包",
    "Import an encrypted keystore file (ethers JSON)": "导入加密的密钥库文件（ethers JSON）",
    "Keystore password": "密钥库密码",
    "Import wallet": "导入钱包",
    "Browser wallet unlocked.": "浏览器钱包已解锁。",
    "Wrong password or bad keystore file.": "密码错误或密钥库文件无效。",
    "MetaMask connected.": "MetaMask 已连接。",
    "Coinbase Wallet connected.": "Coinbase Wallet 已连接。",
    "Use at least 8 characters for the password.": "密码至少需要 8 个字符。",
    "The passwords do not match.": "两次密码不一致。",
    "Browser wallet created. Export the keystore file to back it up.": "浏览器钱包已创建。请导出密钥库文件备份。",
    "Could not create the wallet.": "无法创建钱包。",
    "Choose a keystore file first.": "请先选择密钥库文件。",
    "Browser wallet imported and unlocked.": "浏览器钱包已导入并解锁。",
    "Wrong password or invalid keystore file.": "密码错误或密钥库文件无效。",
    "Browser wallet locked.": "浏览器钱包已锁定。",
    "Browser wallet removed.": "浏览器钱包已移除。",
    "Browser wallet": "浏览器钱包",
    "Manage": "管理",
    "Unlock wallet": "解锁钱包",
    "Connect Ethereum wallet": "连接以太坊钱包",
    "Wallet saved in this browser. It is locked.": "钱包保存在此浏览器中，当前已锁定。",
    "No browser wallet connected.": "未连接浏览器钱包。",
    "Signs with the app taker wallet": "使用应用吃单钱包签名",

    "Network add rejected in MetaMask.": "在 MetaMask 中拒绝了添加网络。",
    "Could not add chain {chain} to MetaMask: {msg}": "无法将以太坊链 {chain} 添加到 MetaMask：{msg}",
    "Network switch rejected in MetaMask.": "在 MetaMask 中拒绝了切换网络。",
    "MetaMask returned no account.": "MetaMask 没有返回账户。",
    "Switch MetaMask to chain {chain} and try again.": "请在 MetaMask 中切换到链 {chain}，然后重试。",
    "Network switch rejected in Coinbase Wallet.": "在 Coinbase Wallet 中拒绝了切换网络。",
    "Coinbase Wallet returned no account.": "Coinbase Wallet 没有返回账户。",
    "Switch Coinbase Wallet to chain {chain} and try again.": "请在 Coinbase Wallet 中切换到链 {chain}，然后重试。",
    "No browser wallet is saved in this browser.": "此浏览器中没有保存的浏览器钱包。",
    "Unlock the browser ETH wallet first.": "请先解锁浏览器 ETH 钱包。",
    "Transaction rejected in the wallet.": "钱包中拒绝了交易。",
    "Wallet transaction failed.": "钱包交易失败。",
    "Unlock your QSC wallet to sign this transaction.": "请解锁你的 QSC 钱包以签署此交易。",
    "Confirm the QSC transaction in your browser wallet.": "请在浏览器钱包中确认 QSC 交易。",
    "Transaction sent. Waiting for the QSC node…": "交易已发送。等待 QSC 节点…",
    "Approve the token for the swap contract in your wallet.": "请在钱包中授权代币给兑换合约。",
    "Approval confirmed. Confirm the lock transaction in your wallet.": "授权已确认。请在钱包中确认锁定交易。",
    "Transaction sent. Waiting for the network…": "交易已发送。等待网络…",
    "Confirm the QSC lock in your browser wallet.": "请在浏览器钱包中确认 QSC 锁定。",
    "Confirm the lock in your Ethereum wallet.": "请在以太坊钱包中确认锁定。",
    "QSC locked. The maker is next.": "QSC 已锁定。接下来由做市方操作。",
    "Locked. The maker is next.": "已锁定。接下来由做市方操作。",
    "Swap started. Watch the steps on the right.": "兑换已开始。请在右侧查看步骤。",
    "Confirm the Ethereum transaction in your wallet.": "请在钱包中确认以太坊交易。",
    "Claim confirmed.": "领取已确认。",
    "Refund confirmed.": "退款已确认。",
    "Claim submitted.": "领取已提交。",
    "Refund submitted.": "退款已提交。",
    "Copied to clipboard.": "已复制到剪贴板。",
    "Copy failed.": "复制失败。",
    "The app backend is not reachable: ": "无法连接应用后端：",
    "App status is not loaded.": "应用状态未加载。",
    "ethers.js did not load.": "ethers.js 未加载。",
    "Connect and unlock a browser ETH wallet first.": "请先连接并解锁浏览器 ETH 钱包。",

    "No active swap": "没有进行中的兑换",
    "Pick a direction and an amount. This app locks the funds, shows every on-chain step, and lets you claim or refund.":
      "选择方向和数量。此应用会锁定资金，显示每一步链上操作，并让你领取或退款。",
    "You lock funds on the source chain.": "你在源链上锁定资金。",
    "The maker locks funds on the other chain.": "做市方在另一条链上锁定资金。",
    "You claim, and the secret is revealed.": "你领取资金，密钥随之公开。",
    "The maker claims with the revealed secret.": "做市方用公开的密钥领取资金。",
    "Waiting for maker": "等待做市方",
    "In progress": "进行中",
    "Settling": "结算中",
    "Completed": "已完成",
    "Refunded": "已退款",
    "Failed": "失败",
    "ETH tx": "ETH 交易",
    "QSC tx": "QSC 交易",
    "Copy": "复制",
    "Claim QSC": "领取 QSC",
    "Claim {asset}": "领取 {asset}",
    "Refund QSC": "退款 QSC",
    "Refund {asset}": "退款 {asset}",
    "Claim starts automatically. Use the button only if it does not start.":
      "领取会自动开始。仅在未开始时点击按钮。",
    "Refund starts automatically. Use the button only if it does not start.":
      "退款会自动开始。仅在未开始时点击按钮。",
    "Claim starts automatically after the transaction is verified against your agreed terms.":
      "交易与你确认的条款核对无误后，领取会自动开始。",
    "Use the button and confirm the decoded transaction terms before signing.":
      "请点击按钮，并在签署前确认解码后的交易条款。",
    "Refusing to sign: {why}": "拒绝签署：{why}",
    "Refusing to sign the login request: {why}": "拒绝签署登录请求：{why}",
    "This browser has no stored terms for this swap. Sign only if these decoded terms are the swap you agreed:":
      "此浏览器没有保存此兑换的条款。仅当这些解码后的条款与你确认的兑换一致时才签署：",
    "Transaction not confirmed.": "交易未确认。",
    "QSC block": "QSC 区块",
    "claim {claim} · refund {refund}": "领取 {claim} · 退款 {refund}",
    "ETH timeout": "ETH 超时",
    "Price": "价格",
    "Activity": "活动记录",

    "expired": "已过期",
    "just now": "刚刚",
    "{n}s ago": "{n} 秒前",
    "{n}m ago": "{n} 分钟前",
    "{n}h ago": "{n} 小时前",

    "Buy: 1 QSC = {buy} {asset} · Sell: 1 QSC = {sell} {asset}": "买入：1 QSC = {buy} {asset} · 卖出：1 QSC = {sell} {asset}",
    "Limits {min}–{max} QSC": "限额 {min}–{max} QSC",
    "{asset} contract:": "{asset} 合约：",
    " (pool below 1000)": "（池子低于 1000）",
    "QSC → {asset} is disabled: the maker {asset} pool is below 1000 {asset}.":
      "QSC → {asset} 已停用：做市方 {asset} 池子低于 1000 {asset}。",
    "Minimum swap is {min} QSC ({out}).": "最小兑换量为 {min} QSC（{out}）。",
    "Maximum swap is {max} QSC ({out}).": "最大兑换量为 {max} QSC（{out}）。",
    "Minimum {asset} amount is {min}.": "最小 {asset} 数量为 {min}。",
    "Your {asset} balance is too low. You have {bal} {asset}.":
      "你的 {asset} 余额不足。你有 {bal} {asset}。",
    "The maker does not have enough QSC for this swap. Maximum is {max} QSC.":
      "做市方 QSC 余额不足，无法完成此兑换。最多可用 {max} QSC。",
    "The maker does not have enough {asset} for this swap. Maximum is {max} {asset}.":
      "做市方 {asset} 余额不足，无法完成此兑换。最多可用 {max} {asset}。",
    "You lock {amt} {asset} first. The maker locks {out} QSC after that.":
      "你先锁定 {amt} {asset}，之后做市方锁定 {out} QSC。",
    "You lock {amt} QSC first. The maker locks {out} {asset} after that.":
      "你先锁定 {amt} QSC，之后做市方锁定 {out} {asset}。",

    "cancelled before lock": "在锁定前已取消",
    "eth locked": "ETH 已锁定",
    "eth claimed": "ETH 已领取",
    "eth refunded": "ETH 已退款",
    "qsc locked": "QSC 已锁定",
    "qsc claimed": "QSC 已领取",
    "qsc refunded": "QSC 已退款",
    "qsc gas top-up sent": "已发送 QSC gas 充值",
    "No taker order": "没有吃单订单",
    "Order already accepted": "订单已被接受",
    "Swap failed": "交换失败",
    "Swap is finished": "交换已结束",
    "Waiting for the taker to lock funds": "等待吃单方锁定资金",
    "No taker record": "没有吃单记录",
    "Already complete": "已完成",
    "Swap was refunded": "交换已退款",
    "Waiting for the maker to lock QSC": "等待做市方锁定 QSC",
    "QSC claim window has closed": "QSC 领取窗口已关闭",
    "Already claimed": "已领取",
    "QSC height unavailable": "QSC 区块高度不可用",
    "No maker position": "没有做市方仓位",
    "Already settled": "已结算",
    "Waiting for the next Ethereum block": "等待下一个以太坊区块",

    "ML-DSA-44 (recommended)": "ML-DSA-44（推荐）",
    "This page needs HTTPS for WebCrypto.": "此页面需要 HTTPS 才能使用 WebCrypto。",
    "Unlock helper did not load. Reload the page.": "解锁组件未加载。请刷新页面。",
    "Unlock your QSC wallet first.": "请先解锁你的 QSC 钱包。",
    "The SLH-DSA signer did not load.": "SLH-DSA 签名器未加载。",
    "The QSC signer did not load.": "QSC 签名器未加载。",
    "No saved wallet in this browser.": "此浏览器中没有保存的钱包。",
    "Wrong passphrase or damaged key.": "密码错误或密钥损坏。",
    "Saved QSC wallet": "已保存的 QSC 钱包",
    "Passphrase": "密码",
    "Unlock and sign in": "解锁并登录",
    "Use another wallet": "使用其他钱包",
    "Wrong passphrase.": "密码错误。",
    "Signature scheme": "签名方案",
    "New passphrase (at least 8 characters)": "新密码（至少 8 个字符）",
    "Repeat passphrase": "重复密码",
    "Create wallet and sign in": "创建钱包并登录",
    "Back": "返回",
    "Use a passphrase of at least 8 characters.": "密码至少需要 8 个字符。",
    "The passphrases do not match.": "两次密码不一致。",
    "The wallet service returned an empty wallet.": "钱包服务返回了空钱包。",
    "This browser already holds a wallet. Replace it?": "此浏览器已有一个钱包。要替换它吗？",
    "Wallet file (wallet.json)": "钱包文件（wallet.json）",
    "Passphrase of the file (if encrypted)": "文件密码（如果已加密）",
    "Or paste the secret key (hex)": "或粘贴私钥（十六进制）",
    "Secret key": "私钥",
    "New passphrase for this device (at least 8 characters)": "此设备的新密码（至少 8 个字符）",
    "Import and sign in": "导入并登录",
    "Import failed.": "导入失败。",
    "Open saved wallet": "打开已保存的钱包",
    "Create a new QSC wallet": "创建新的 QSC 钱包",
    "Import a QSC wallet": "导入 QSC 钱包",
    "No address in this file.": "此文件中没有地址。",
    "Choose a wallet file or paste a secret key.": "请选择钱包文件或粘贴私钥。",
    "This entry has no secret key.": "此条目没有私钥。",
    "This file is encrypted. Enter its passphrase.": "此文件已加密。请输入文件密码。",
    "Cannot read the signature scheme of this wallet.": "无法识别此钱包的签名方案。",
    "Could not derive the QSC address.": "无法推导 QSC 地址。",
    "Request failed ({status})": "请求失败（{status}）",
    "Request timed out. The server did not answer.": "请求超时，服务器没有响应。",
    "The app backend is not reachable.": "无法连接应用后端。",
    "Recovery phrase": "助记词",
    "Enter your 24 BIP39 words": "输入你的 24 个 BIP39 单词",
    "Your 24-word recovery phrase": "你的 24 个单词助记词",
    "Write these words on paper and keep them offline. Anyone with these words can take your coins.": "请把这些单词抄在纸上并离线保存。任何人得到这些单词就能取走你的币。",
    "I wrote the words down": "我已抄下这些单词",
    "Check your recovery phrase": "核对你的助记词",
    "Enter the words at these positions from your recovery phrase.": "请输入助记词中对应位置的单词。",
    "Word {n}": "第 {n} 个单词",
    "The words do not match. Check your paper and try again.": "单词不匹配。请检查后重试。",
    "Confirm and sign in": "确认并登录",
    "Back to the words": "返回查看单词",
    "Key index": "密钥索引",
    "Key index must be between 0 and 4294967295.": "密钥索引必须在 0 到 4294967295 之间。",
    "BIP39 passphrase (optional)": "BIP39 口令（可选）",
    "Restore from 24 words": "用 24 个单词恢复",
    "Restore wallet and sign in": "恢复钱包并登录",
    "A recovery phrase must have 24 words.": "助记词必须为 24 个单词。",
    "Word {n} is not in the BIP39 word list.": "第 {n} 个单词不在 BIP39 词表中。",
    "The recovery phrase checksum is not valid.": "助记词校验和无效。",
    "Taker QSC": "交易方 QSC",
    "Taker ETH": "交易方 ETH",
    "Type each word or pick one of the three suggestions.": "输入每个单词，或从三个建议中选择一个。",
    "{count} of 24 words": "已输入 {count} / 24 个单词",
    "Checking…": "校验中…",
    "Phrase is valid.": "助记词有效。",
    "Recovery word list did not load. Reload the page.": "助记词词表未加载。请刷新页面。",
    "Could not recover the wallet.": "无法恢复钱包。",
    "too many wallet requests; try again later": "钱包请求过多，请稍后再试。",
  };

  const PATTERNS = [
    [/^Lock (.+)$/, (m, a) => `锁定 ${a}`],
    [/^Maker locks (.+)$/, (m, a) => `做市方锁定 ${a}`],
    [/^Maker claims (.+)$/, (m, a) => `做市方领取 ${a}`],
    [/^Claim (.+)$/, (m, a) => `领取 ${a}`],
    [/^Refund (.+)$/, (m, a) => `退款 ${a}`],
    [/^Maker refunds (.+)$/, (m, a) => `做市方退款 ${a}`],
    [/^(.+) (.+) locked in the HTLC contract$/, (m, a, b) => `${a} ${b} 已锁定在 HTLC 合约中`],
    [/^(.+) QSC locked for you, plus a small gas top-up$/, (m, a) => `已为你锁定 ${a} QSC，并附带少量 gas 充值`],
    [/^(.+) QSC locked for you$/, (m, a) => `已为你锁定 ${a} QSC`],
    [/^The maker uses the revealed secret to claim (.+)$/, (m, a) => `做市方用公开的密钥领取 ${a}`],
    [/^(.+) QSC locked for the maker$/, (m, a) => `已为做市方锁定 ${a} QSC`],
    [/^(.+) (.+) locked for you in the HTLC contract$/, (m, a, b) => `${a} ${b} 已为你锁定在 HTLC 合约中`],
    [/^(.+) returned to you$/, (m, a) => `${a} 已退还给你`],
    [/^(.+) returned to the maker$/, (m, a) => `${a} 已退还给做市方`],
    [/^(eth|qsc) lock failed: (.*)$/i, (m, a, b) => `${a.toUpperCase()} 锁定失败：${b}`],
    [/^QSC claim opens at block (\d+) \(now (\d+)\)$/, (m, a, b) => `QSC 领取在第 ${a} 区块开放（当前 ${b}）`],
    [/^QSC refund opens at block (\d+) \(now (\d+)\)$/, (m, a, b) => `QSC 退款在第 ${a} 区块开放（当前 ${b}）`],
    [/^(.+) lock is (.+)$/, (m, a, b) => `${a} 锁定状态：${b}`],
    [/^(.+) swap is (.+)$/, (m, a, b) => `${a} 交换状态：${b}`],
    [/^your QSC balance is too low for this swap$/, () => "你的 QSC 余额不足，无法完成此兑换。"],
    [/^your (\w+) balance is too low for this swap$/, (m, a) => `你的 ${a} 余额不足，无法完成此兑换。`],
    [/^the maker QSC balance is too low for this swap$/, () => "做市方 QSC 余额不足，无法完成此兑换。"],
    [/^the maker (\w+) balance is too low for this swap$/, (m, a) => `做市方 ${a} 余额不足，无法完成此兑换。`],
    [/^your ETH balance is too low for the network fee.*$/, () => "你的 ETH 余额不足，无法支付网络手续费。"],
    [/^the maker ETH balance is too low for the network fee.*$/, () => "做市方 ETH 余额不足，无法支付网络手续费。"],
    [/^(.+) lock has timed out$/, (m, a) => `${a} 锁定已超时`],
    [/^(.+) already claimed by the maker$/, (m, a) => `${a} 已被做市方领取`],
    [/^(.+) already refunded$/, (m, a) => `${a} 已退款`],
    [/^(.+) refund opens in (\d+)s$/, (m, a, b) => `${a} 退款将在 ${b} 秒后开放`],
    [/^Unrecognised secret key length \((\d+) bytes\)\.$/, (m, a) => `无法识别私钥长度（${a} 字节）。`],
  ];

  let lang = localStorage.getItem(STORE)
    || ((navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en");
  let onChange = null;

  function t(key, vars) {
    let s = (lang === "zh" && ZH[key] != null) ? ZH[key] : key;
    if (vars) {
      s = s.replace(/\{(\w+)\}/g, (m, k) => (vars[k] != null ? String(vars[k]) : m));
    }
    return s;
  }

  function tr(text) {
    const s = String(text ?? "");
    if (lang !== "zh" || !s) return s;
    if (ZH[s] != null) return ZH[s];
    for (const [re, fn] of PATTERNS) {
      if (re.test(s)) return s.replace(re, fn);
    }
    return s;
  }

  function apply() {
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
    const title = document.querySelector("title");
    if (title) title.textContent = t("QSwap · QSC ↔ USDC / USDT atomic swap");
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      el.textContent = t(el.dataset.i18n);
    });
    document.querySelectorAll("[data-i18n-ph]").forEach((el) => {
      el.placeholder = t(el.dataset.i18nPh);
    });
    document.querySelectorAll("[data-i18n-aria]").forEach((el) => {
      el.setAttribute("aria-label", t(el.dataset.i18nAria));
    });
    document.querySelectorAll(".lang-select").forEach((sel) => {
      sel.value = lang;
    });
  }

  function setLang(next) {
    lang = next === "zh" ? "zh" : "en";
    localStorage.setItem(STORE, lang);
    apply();
    if (typeof onChange === "function") onChange(lang);
  }

  document.addEventListener("DOMContentLoaded", () => {
    apply();
    document.querySelectorAll(".lang-select").forEach((sel) => {
      sel.onchange = () => setLang(sel.value);
    });
  });

  return {
    get lang() { return lang; },
    set onChange(fn) { onChange = fn; },
    t, tr, apply, setLang,
  };
})();

const t = I18N.t;
const tr = I18N.tr;
