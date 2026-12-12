import { readFileSync, writeFileSync } from 'node:fs'

const html = readFileSync('dist/index.html', 'utf8')
if (/<script\b[^>]*\ssrc=|<link\b[^>]*\brel=["']stylesheet["']/i.test(html)) {
  throw new Error('The Python server needs a standalone page with inline scripts and styles.')
}
// The scroll-lock stylesheet includes spaces on otherwise empty lines.
writeFileSync('bundle.html', html.replace(/^[ \t]+$/gm, ''))
