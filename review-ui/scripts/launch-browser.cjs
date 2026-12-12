const { existsSync } = require('node:fs')
const { chromium } = require('playwright')

module.exports = function launchBrowser() {
  const chrome = 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'
  const executablePath = process.env.PLAYWRIGHT_CHROME_PATH ||
    (process.platform === 'win32' && existsSync(chrome) ? chrome : undefined)
  return chromium.launch({ headless: true, executablePath })
}
