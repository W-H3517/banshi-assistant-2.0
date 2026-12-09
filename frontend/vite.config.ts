import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'
import { viteStaticCopy } from 'vite-plugin-static-copy'
export default defineConfig({
  // Element Plus 按需引入：模板里用到哪个组件（含 v-loading）才打包它和它的样式。
  plugins: [vue(), Components({ resolvers: [ElementPlusResolver()], dts: false }), viteStaticCopy({ targets: ['cmaps', 'standard_fonts', 'wasm'].map(dir => ({
    // 插件默认保留源目录层级；去掉前缀，让文件落在 pdfjs 请求的 /pdfjs/<dir>/ 下。
    src: `node_modules/pdfjs-dist/${dir}/*`, dest: `pdfjs/${dir}`, rename: { stripBase: true },
  })) })],
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        // 保留浏览器访问的 Host，让后端的 Origin / Host 同源校验正常工作。
        changeOrigin: false,
      },
    },
  },
})
