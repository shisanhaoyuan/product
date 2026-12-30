import { createRouter, createWebHashHistory } from 'vue-router';
import { useAuth } from './composables/useAuth';

export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', redirect: '/products' },
    { path: '/login', component: () => import('./views/LoginView.vue') },
    { path: '/account', component: () => import('./views/AccountView.vue') },
    { path: '/users', component: () => import('./views/UsersView.vue') },
    { path: '/amazon-canada-products', component: () => import('./views/ProductsView.vue') },
    {
      path: '/amazon-canada-product/:id',
      component: () => import('./views/ProductDetailView.vue'),
    },
    { path: '/products', component: () => import('./views/ProductsView.vue') },
    { path: '/saleyee-patrol', component: () => import('./views/GigaPatrolView.vue') },
    { path: '/giga-canada-patrol', component: () => import('./views/GigaPatrolView.vue') },
    { path: '/giga-canada-products', component: () => import('./views/ProductsView.vue') },
    { path: '/giga-canada-product/:id', component: () => import('./views/ProductDetailView.vue') },
    { path: '/giga-patrol', component: () => import('./views/GigaPatrolView.vue') },
    { path: '/saleyee-products', component: () => import('./views/ProductsView.vue') },
    { path: '/saleyee-product/:id', component: () => import('./views/ProductDetailView.vue') },
    { path: '/giga-products', component: () => import('./views/ProductsView.vue') },
    { path: '/giga-product/:id', component: () => import('./views/ProductDetailView.vue') },
    { path: '/review', component: () => import('./views/ProductsView.vue') },
    { path: '/product/:id', component: () => import('./views/ProductDetailView.vue') },
    { path: '/prelisting', component: () => import('./views/PrelistingView.vue') },
    { path: '/prelisting/:id', component: () => import('./views/PrelistingView.vue') },
    { path: '/walmart-review', component: () => import('./views/WalmartReviewView.vue') },
    { path: '/walmart-accounts', component: () => import('./views/WalmartAccountsView.vue') },
    { path: '/sales-ranking', component: () => import('./views/SalesRankingView.vue') },
    { path: '/account-activity-stats', component: () => import('./views/AccountActivityStatsView.vue') },
    { path: '/store-orders', component: () => import('./views/StoreOrdersView.vue') },
    { path: '/store-items', component: () => import('./views/StoreItemsView.vue') },
    { path: '/store-price-settings', component: () => import('./views/StorePriceSettingsView.vue') },
    { path: '/listing-quality', component: () => import('./views/ListingQualityView.vue') },
    { path: '/listing-stores', component: () => import('./views/ListingStoresView.vue') },
    { path: '/blacklist', component: () => import('./views/BlacklistView.vue') },
    { path: '/imports', component: () => import('./views/ImportsView.vue') },
    { path: '/integrations', component: () => import('./views/IntegrationsView.vue') },
    { path: '/stock-patrol', component: () => import('./views/StockPatrolView.vue') },
    { path: '/keepa-patrol', component: () => import('./views/KeepaPatrolView.vue') },
    { path: '/order-sync', component: () => import('./views/OrderSyncView.vue') },
    { path: '/:pathMatch(.*)*', redirect: '/products' },
  ],
  scrollBehavior: () => ({ top: 0 }),
});

router.beforeEach(async (to) => {
  const { auth, refreshAuth } = useAuth();
  if (!auth.ready) {
    try {
      await refreshAuth();
    } catch {
      return to.path === '/login' ? true : '/login';
    }
  }
  if (!auth.enabled) return ['/login', '/account', '/users', '/order-sync', '/keepa-patrol', '/stock-patrol'].includes(to.path) ? '/products' : true;
  if (!auth.user) return to.path === '/login' ? true : '/login';
  if (auth.user.must_change_password && to.path !== '/account') return '/account';
  if (auth.user.role === 'stock_patrol')
    return ['/stock-patrol', '/account'].includes(to.path) ? true : '/stock-patrol';
  if (['/order-sync', '/keepa-patrol', '/stock-patrol'].includes(to.path) && !auth.user.catalog_admin) return '/integrations';
  if (to.path === '/login') return '/products';
  return true;
});
