import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

/** 仅在 `vite dev` 内存提供 /dev-login.html，绝对不进入 dist/ 与 Android APK 构建产物 */
function devLoginPlugin(): Plugin {
  const html = `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>dev login</title></head><body><script>
const q = new URLSearchParams(location.search)
const username = q.get('username') || 'zhouqi'
const rawTarget = q.get('to') || '/'
const target = (rawTarget.startsWith('/') && !rawTarget.startsWith('//')) ? rawTarget : '/'
const theme = q.get('theme')
if (theme === 'light' || theme === 'dark' || theme === 'system') localStorage.setItem('pms_theme', theme)
fetch('/api/auth/login', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({ username, password: q.get('pw') || '123456' }),
}).then(async r => {
  const d = await r.json()
  if (!r.ok || !d.token) throw new Error(d.detail || '登录失败')
  localStorage.setItem('pms_token', d.token)
  localStorage.setItem('pms_refresh', d.refresh_token)
  localStorage.setItem('pms_token_exp', String(Date.now() + d.expires_in * 1000))
  localStorage.setItem('pms_user', JSON.stringify(d.user))
  localStorage.setItem('pms_active_hotel', JSON.stringify({ id: d.user.hotel_id, name: d.user.hotel_name }))
  setTimeout(() => { location.href = target }, 300)
}).catch(e => { document.body.textContent = e?.message || '登录失败：请确认后端已启动' })
</script></body></html>`
  return {
    name: 'dev-login-only',
    apply: 'serve',
    configureServer(server) {
      server.middlewares.use('/dev-login.html', (_req, res) => {
        res.setHeader('Content-Type', 'text/html; charset=utf-8')
        res.end(html)
      })
    },
  }
}

export default defineConfig({
  plugins: [react(), tailwindcss(), devLoginPlugin()],
  server: {
    port: 5173,
    proxy: {
      '/api': process.env.VITE_API_PROXY || 'http://127.0.0.1:8000',
    },
  },
})
