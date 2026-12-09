import { createApp } from 'vue'
import { createPinia } from 'pinia'
// Element Plus 组件由构建插件按需引入；基础变量先于主题覆盖加载，覆盖才能生效。
// 脚本里直接调用的消息、确认框和通知不经过模板，样式在这里引入。
import 'element-plus/theme-chalk/base.css'
import 'element-plus/es/components/message/style/css'
import 'element-plus/es/components/message-box/style/css'
import 'element-plus/es/components/notification/style/css'
import App from './App.vue'
import { router } from './router'
import './styles/tokens.css'
import './styles/element.css'
import './styles/panes.css'
import './style.css'

createApp(App).use(createPinia()).use(router).mount('#app')
