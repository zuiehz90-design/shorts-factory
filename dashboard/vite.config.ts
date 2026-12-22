import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The built dashboard is mounted by FastAPI at /app/. During `npm run dev`,
// Vite serves it at http://localhost:5173/app/ and proxies API calls to the
// local backend on port 8000.
export default defineConfig({
  base: '/app/',
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
});
