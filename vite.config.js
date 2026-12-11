import { defineConfig } from 'vite';
import { fileURLToPath } from 'node:url';
import tailwind from '@tailwindcss/vite';

export default defineConfig({
  root: 'web',
  plugins: [tailwind()],
  build: {
    outDir: '../dist',
    emptyOutDir: true,
    target: 'safari17.4',
    rolldownOptions: {
      input: [
        fileURLToPath(new URL('./web/index.html', import.meta.url)),
        fileURLToPath(new URL('./web/status.html', import.meta.url)),
      ],
    },
  },
});
