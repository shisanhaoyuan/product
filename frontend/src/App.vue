<script setup lang="ts">
import { computed, onErrorCaptured, ref } from 'vue';
import { useRoute } from 'vue-router';
import AppIcon from './components/AppIcon.vue';
import NavigationDropdown from './components/NavigationDropdown.vue';
import KeepaQuota from './components/KeepaQuota.vue';
import { productSources, sourceFromPath } from './utils/productSources';
import { useCatalog } from './composables/useCatalog';
import { useAuth } from './composables/useAuth';
import { request } from './api/client';
const { auth } = useAuth();
async function logout() {
  try {
    await request('/api/auth/logout', { method: 'POST' });
    window.location.replace('/#/login');
    window.location.reload();
  } catch {
    fatalError.value = '退出失败，请重试';
  }
}
const route = useRoute();
const patrolOnly = computed(() => auth.user?.role === 'stock_patrol');
const loginPage = computed(() => route.path === '/login');
const { stats } = useCatalog();
const fatalError = ref('');
// Add future product sources here to keep their navigation under one entry.
const catalogSources = productSources;
const navigation = [
  { path: '/prelisting', name: '预上架', icon: 'Upload' },
  { path: '/walmart-review', name: '审核进度', icon: 'ScanLine' },
  { path: '/store-items', name: '店铺商品管理', icon: 'Package' },
  { path: '/store-price-settings', name: '寻店价格设置', icon: 'Store' },
  { path: '/listing-quality', name: 'Listing 质量', icon: 'LayoutGrid' },
  { path: '/store-orders', name: '店铺订单', icon: 'List' },
  { path: '/sales-ranking', name: '商品销量总榜', icon: 'Layers' },
  { path: '/account-activity-stats', name: '账号工作统计', icon: 'Database' },
  { path: '/listing-stores', name: '店铺管理', icon: 'Store' },
  { path: '/blacklist', name: '卖家黑名单', icon: 'ShieldCheck' },
  { path: '/integrations', name: '数据接入', icon: 'Cable' },
  { path: '/imports', name: '导入记录', icon: 'History' },
];
const current = computed(() =>
  productSources.some((s) => route.path.startsWith(s.detail))
    ? sourceFromPath(route.path).label + '商品详情'
    : route.path.startsWith('/prelisting/')
      ? '预上架批次'
      : route.path === '/walmart-accounts'
        ? '店铺管理 · 沃尔玛绑定'
        : route.path === '/listing-stores'
          ? '店铺管理 · 店铺资料'
          : route.path === '/saleyee-patrol'
            ? '赛盈价格与库存巡查'
            : route.path === '/giga-canada-patrol'
              ? '云仓 Canada 价格与库存巡查'
              : route.path === '/giga-patrol'
                ? '云仓 US 价格与库存巡查'
                : [...catalogSources, ...navigation, { path: '/stock-patrol', name: '亚马逊库存巡检' }, { path: '/keepa-patrol', name: 'Keepa 价格巡查' }, { path: '/order-sync', name: '数据接入 · 订单采购链接同步' }].find((item) => item.path === route.path)
                    ?.name || '商品库',
);
const activeCatalogPath = computed(() => catalogSources.find((item) => active(item.path))?.path);
function active(path: string) {
  if (path === '/integrations') return ['/integrations', '/order-sync', '/keepa-patrol', '/stock-patrol'].includes(route.path);
  if (path === '/prelisting') return route.path.startsWith('/prelisting');
  if (path === '/listing-stores')
    return ['/listing-stores', '/walmart-accounts'].includes(route.path);
  if (path === '/saleyee-products') return route.path.startsWith('/saleyee-');
  if (path === '/giga-canada-products') return route.path.startsWith('/giga-canada-');
  if (path === '/giga-products')
    return route.path.startsWith('/giga-') && !route.path.startsWith('/giga-canada-');
  if (path === '/products') return route.path.startsWith('/product') || route.path === '/review';
  return route.path === path;
}
onErrorCaptured((error) => {
  fatalError.value = error.message;
  return false;
});
</script>
<template>
  <header v-if="!loginPage && route.matched.length" class="site-header" :class="{ 'listing-header': route.path.startsWith('/prelisting/') }">
    <div class="header-inner">
      <RouterLink class="logo" :to="patrolOnly ? '/stock-patrol' : '/products'" title="集物 · 商品库"
        ><span class="logo-symbol"><AppIcon name="Layers" /></span
        ><span>集物<span class="logo-sub">Product library</span></span></RouterLink
      >
      <nav
        v-if="!patrolOnly && auth.ready && (!auth.enabled || (auth.user && !auth.user.must_change_password))"
        class="top-nav"
        aria-label="主导航"
      >
        <NavigationDropdown
          label="商品库"
          :items="
            catalogSources.map((item) => ({
              ...item,
              count: item.path === '/products' ? stats?.listings : undefined,
            }))
          "
          :active-path="activeCatalogPath"
        />
        <RouterLink
          v-for="item in navigation"
          :key="item.path"
          :to="item.path"
          :class="{ active: active(item.path) }"
          :title="item.name"
        >
          <span class="nav-icon"><AppIcon :name="item.icon" /></span><span>{{ item.name }}</span>
        </RouterLink>
      </nav>
      <div class="header-status">
        <KeepaQuota v-if="!patrolOnly && auth.ready && (!auth.enabled || (auth.user && !auth.user.must_change_password))" />
        <template v-if="auth.enabled && auth.user">
          <RouterLink
            v-if="!patrolOnly && !auth.user.must_change_password"
            class="detail-link"
            to="/users"
            >团队</RouterLink
          >
          <RouterLink v-if="patrolOnly && !auth.user.must_change_password" class="detail-link" to="/stock-patrol">库存巡检</RouterLink>
          <RouterLink class="detail-link" to="/account">{{ auth.user.username }}</RouterLink>
          <button class="btn small" @click="logout">退出</button>
        </template>
        <template v-else
          ><span class="local-pill"><i></i> {{ auth.enabled ? '团队商品库' : '本机数据库' }}</span
          ><span class="avatar">集</span></template
        >
      </div>
    </div>
  </header>
  <main :class="{ 'giga-page': route.path.startsWith('/giga-') }">
    <div v-if="!loginPage && route.matched.length" class="topbar">
      <div class="breadcrumb">
        <span>工作空间</span><AppIcon name="ChevronRight" /><span id="breadcrumb-current">{{
          current
        }}</span>
      </div>
      <span class="workspace-caption">JIWU / PRODUCT WORKSPACE</span>
    </div>
    <div :id="loginPage ? 'login-root' : 'app'" aria-live="polite">
      <div v-if="fatalError" class="error-box">
        页面加载失败：{{ fatalError }}<button class="btn" @click="fatalError = ''">重试</button>
      </div>
      <RouterView v-else />
    </div>
  </main>
</template>
