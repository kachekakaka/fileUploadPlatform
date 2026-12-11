import { createApp } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import { ElButton } from 'element-plus'
import 'element-plus/es/components/button/style/css'
import App from './App.vue'
import './styles.css'
import { startEmbed } from '../embed/protocol'
import { embeddedDeployment } from '../embed/context'

const overview = () => import('../features/overview/Overview.vue')
const accounts = () => import('../features/accounts/Accounts.vue')
const upload = () => import('../features/upload/BaiduUpload.vue')
const batch = () => import('../features/batches/BatchDetail.vue')
const works = () => import('../features/works/Works.vue')
const work = () => import('../features/works/WorkDetail.vue')
const tasks = () => import('../features/tasks/Tasks.vue')
const task = () => import('../features/tasks/TaskDetail.vue')
const schedules = () => import('../features/schedules/Schedules.vue')
const settings = () => import('../features/settings/Settings.vue')

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', component: overview, alias: ['/overview', '/embed/app/overview'] },
    { path: '/accounts', component: accounts, alias: ['/embed/accounts', '/embed/app/accounts'] },
    { path: '/upload', component: upload, alias: '/embed/app/upload' },
    { path: '/batches/:id', component: batch, alias: ['/embed/batches/:id', '/embed/app/batches/:id'] },
    { path: '/works', component: works, alias: ['/embed/works', '/embed/app/works'] },
    { path: '/works/:id', component: work, alias: ['/embed/works/:id', '/embed/app/works/:id'] },
    { path: '/tasks', component: tasks, alias: ['/embed/tasks', '/embed/app/tasks'] },
    { path: '/tasks/:id', component: task, alias: ['/embed/tasks/:id', '/embed/app/tasks/:id'] },
    { path: '/schedules', component: schedules, alias: '/embed/app/schedules' },
    { path: '/settings', component: settings, alias: '/embed/app/settings' },
  ],
  scrollBehavior: () => ({ top: 0 }),
})
router.beforeEach(to => {
  if (embeddedDeployment && to.path.startsWith('/embed/') && to.query.deployment !== embeddedDeployment) {
    return { path: to.path, query: { ...to.query, deployment: embeddedDeployment }, hash: to.hash, replace: true }
  }
})
createApp(App).component('ElButton', ElButton).use(router).mount('#app')
void startEmbed(router)
