import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { fileURLToPath } from 'node:url'

const root = new URL('.', import.meta.url)

export default defineConfig({
  plugins: [react()],
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  build: {
    outDir: fileURLToPath(new URL('../.run/hub-widgets/', root)),
    emptyOutDir: false,
    lib: {
      entry: fileURLToPath(new URL('src/hub-widgets.jsx', root)),
      name: 'CoMindHubWidgets',
      formats: ['iife'],
      fileName: () => 'widgets.js',
      cssFileName: 'widgets',
    },
  },
})
