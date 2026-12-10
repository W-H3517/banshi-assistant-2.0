import { createRouter, createWebHashHistory } from 'vue-router'
import { useAuthStore } from './stores/auth'

declare module 'vue-router' {
  interface RouteMeta {
    /** 顶栏显示的页面标题和副标题。 */
    title?: [string, string]
    /** 仅管理员（含高级管理员）可进入。 */
    staff?: boolean
    /** 仅高级管理员可进入。 */
    super?: boolean
  }
}

// 使用 hash 地址（/#/chat/…）：后端只托管静态文件，刷新任意页面都不需要后端配合。
export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/login', name: 'login', component: () => import('./views/LoginView.vue') },
    { path: '/password', name: 'password', component: () => import('./views/PasswordView.vue') },
    {
      path: '/',
      component: () => import('./layouts/WorkspaceLayout.vue'),
      children: [
        { path: '', redirect: { name: 'chat' } },
        {
          path: 'chat/:id?', name: 'chat', component: () => import('./views/ChatView.vue'),
          meta: { title: ['办事助手', '让办理有据可循'] },
        },
        { path: 'library', redirect: { name: 'library', params: { tab: 'documents' } } },
        {
          path: 'library/:tab(documents|experiences)/:id?', name: 'library',
          component: () => import('./views/LibraryView.vue'),
          meta: { title: ['知识库', '部门共享资料'] },
        },
        {
          path: 'experiences/new', name: 'record', component: () => import('./views/RecordView.vue'),
          meta: { title: ['记录经验', '把办事的经验留给同事'] },
        },
        {
          path: 'experiences/mine', name: 'mine', component: () => import('./views/MineView.vue'),
          meta: { title: ['我的记录', '我提交的经验'] },
        },
        {
          path: 'admin/review/:id?', name: 'review', component: () => import('./views/ReviewView.vue'),
          meta: { title: ['管理工作台', '审核与发布经验'], staff: true },
        },
        {
          path: 'admin/feedback/:id?', name: 'feedback', component: () => import('./views/FeedbackView.vue'),
          meta: { title: ['回答反馈', '员工对回答的赞和踩'], staff: true },
        },
        {
          path: 'admin/chunk-marks', name: 'chunk-marks', component: () => import('./views/ChunkMarksView.vue'),
          meta: { title: ['片段标记', '有问题、不参与检索的片段'], staff: true },
        },
        {
          path: 'admin/users', name: 'users', component: () => import('./views/UsersView.vue'),
          meta: { title: ['用户管理', '账号、密码与权限'], super: true },
        },
      ],
    },
    // 用路径而不是路由名重定向：按名字重定向会把 rest 参数带给聊天路由并触发警告。
    { path: '/:rest(.*)*', redirect: '/chat' },
  ],
})

router.beforeEach(async to => {
  const auth = useAuthStore()
  if (!auth.restored) await auth.restore()
  if (to.name === 'login') return auth.user ? { name: 'chat' } : true
  // 未登录时记下原地址，登录后回到这里。
  if (!auth.user) return { name: 'login', query: to.fullPath === '/' ? {} : { redirect: to.fullPath } }
  // 仍在用初始密码时只能停在改密码页。
  if (auth.user.must_change_password && to.name !== 'password') {
    return { name: 'password', query: to.fullPath === '/' ? {} : { redirect: to.fullPath } }
  }
  if ((to.meta.staff && !auth.isStaff) || (to.meta.super && !auth.isSuper)) return { name: 'chat' }
  return true
})
