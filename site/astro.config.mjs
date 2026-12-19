import { defineConfig } from 'astro/config';

// Dev only: serve public/<dir>/index.html at /<dir>/ like Vercel does in production.
const publicDirIndex = {
  name: 'public-dir-index',
  configureServer(server) {
    server.middlewares.use((req, _res, next) => {
      if (req.url === '/cockpit-demo' || req.url === '/cockpit-demo/') {
        req.url = '/cockpit-demo/index.html';
      }
      next();
    });
  },
};

// Set `site` to the final production URL once it is known.
export default defineConfig({
  site: 'https://j-stack.vercel.app',
  output: 'static',
  trailingSlash: 'ignore',
  vite: { plugins: [publicDirIndex] },
});
