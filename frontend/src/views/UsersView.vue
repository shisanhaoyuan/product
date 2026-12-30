<script setup lang="ts">
import { onMounted, ref } from 'vue';
import { request } from '../api/client';
import { useAuth, type User } from '../composables/useAuth';
import { errorMessage } from '../utils/display';
const { auth } = useAuth();
const users = ref<User[]>([]),
  username = ref(''),
  password = ref(''),
  busy = ref(false),
  error = ref('');
const audit = ref<
  { id: number; at: number; username: string | null; action: string; target: string }[]
>([]);
const editingPassword = ref<User | null>(null);
const newPassword = ref('');
const showNewPassword = ref(false);
const showCreatePassword = ref(false);
const notice = ref('');
const patrolOnly = ref(false);

/** 打开或关闭所选成员的密码编辑区，同时清空上一次输入。 */
function editPassword(user: User | null) {
  editingPassword.value = user;
  newPassword.value = '';
  showNewPassword.value = false;
  notice.value = '';
  error.value = '';
}

/** 保存新密码并清空明文输入。修改本人密码后进入登录页。 */
async function resetPassword() {
  const member = editingPassword.value;
  if (!member || busy.value) return;
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    await request(`/api/admin/users/${member.id}/password`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ new_password: newPassword.value }),
    });
    editPassword(null);
    if (member.id === auth.user?.id) {
      window.location.replace('/#/login');
      window.location.reload();
      return;
    }
    notice.value = `${member.username} 的密码已重置，下次登录需修改临时密码。`;
    await load();
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
/** 读取团队成员和审计记录，更新管理页。 */
async function load() {
  [users.value, audit.value] = await Promise.all([
    request<User[]>('/api/admin/users'),
    request<typeof audit.value>('/api/admin/audit'),
  ]);
}
onMounted(() =>
  load().catch((reason) => {
    error.value = errorMessage(reason);
  }),
);
async function create() {
  busy.value = true;
  error.value = '';
  try {
    await request('/api/admin/users', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: username.value,
        role: patrolOnly.value ? 'stock_patrol' : 'viewer',
        password: password.value,
      }),
    });
    patrolOnly.value = false;
    username.value = '';
    password.value = '';
    showCreatePassword.value = false;
    await load();
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
async function update(user: User, nextRole: string, active: boolean) {
  busy.value = true;
  error.value = '';
  try {
    await request('/api/admin/users/' + user.id, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: nextRole, active }),
    });
    await load();
  } catch (reason) {
    error.value = errorMessage(reason);
    await load().catch(() => {});
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <div class="page-heading">
    <div>
      <p class="eyebrow">TEAM ACCESS</p>
      <h1>团队账号</h1>
    </div>
  </div>
  <p class="subtitle">
    亚马逊链接和 ASIN 采集的商品仅导入人和商品库管理员可见。JSON 文件导入的商品全员共享。
  </p>
  <p v-if="error" class="error-box" role="alert">{{ error }}</p>
  <p v-if="notice" class="notice" role="status">{{ notice }}</p>
  <div class="integration-grid">
    <section class="section">
      <div class="section-head"><h2>成员</h2></div>
      <div class="table-scroll">
        <table class="data-table">
          <thead>
            <tr>
              <th>账号</th>
              <th>商品库权限</th>
              <th>状态</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            <template v-for="user in users" :key="user.id">
            <tr>
              <td>{{ user.username }}</td>
              <td>{{ user.role === 'stock_patrol' ? '库存巡检 · 长期登录' : user.catalog_admin ? '商品库管理员' : '团队成员' }}</td>
              <td>{{ user.active ? '启用' : '禁用' }}</td>
              <td>
                <button
                  class="btn small"
                  :disabled="busy || user.id === auth.user?.id || !!user.catalog_admin || (user.role === 'stock_patrol' && !auth.user?.catalog_admin)"
                  @click="update(user, user.role, !user.active)"
                >
                  {{ user.active ? '禁用' : '启用' }}
                </button>
                <button v-if="auth.user?.catalog_admin || user.id === auth.user?.id" class="btn small" :disabled="busy" :aria-expanded="editingPassword?.id === user.id"
                  @click="editPassword(editingPassword?.id === user.id ? null : user)">重置密码</button>
              </td>
            </tr>
            <tr v-if="editingPassword?.id === user.id">
              <td colspan="4">
                <form class="password-editor" @submit.prevent="resetPassword">
                  <label :for="`member-password-${user.id}`">{{ user.username }} 的新密码</label>
                  <div class="password-input">
                    <input :id="`member-password-${user.id}`" v-model="newPassword" class="text-input"
                      :type="showNewPassword ? 'text' : 'password'" required minlength="12" maxlength="256"
                      autocomplete="new-password" placeholder="12–256 个字符" :disabled="busy" />
                    <button type="button" class="btn small" :aria-pressed="showNewPassword" :disabled="busy"
                      @click="showNewPassword = !showNewPassword">{{ showNewPassword ? '隐藏密码' : '显示密码' }}</button>
                  </div>
                  <p class="muted">现有密码无法还原显示。保存后该账号所有设备需重新登录。</p>
                  <div class="password-actions">
                    <button class="btn primary small" :disabled="busy">保存新密码</button>
                    <button type="button" class="btn small" :disabled="busy" @click="editPassword(null)">取消</button>
                  </div>
                </form>
              </td>
            </tr>
            </template>
          </tbody>
        </table>
      </div>
    </section>
    <section class="section">
      <div class="section-head"><h2>添加成员</h2></div>
      <form class="account-form" @submit.prevent="create">
        <label v-if="auth.user?.catalog_admin">账号用途
          <select v-model="patrolOnly" class="text-input" :disabled="busy">
            <option :value="false">普通团队成员</option>
            <option :value="true">库存巡检专用</option>
          </select>
        </label>
        <p v-if="patrolOnly" class="subtitle">仅可巡检库存。首次改密后长期登录，退出、禁用或重置密码后失效。</p>
        <label
          >账号<input
            v-model="username"
            class="text-input"
            required
            pattern="[a-z0-9][a-z0-9_.-]{2,63}"
            autocomplete="off"
            :disabled="busy"
            placeholder="3–64 位小写字母、数字、点、横线或下划线"
        /></label>
        <label
          >临时密码<input
            v-model="password"
            class="text-input"
            :type="showCreatePassword ? 'text' : 'password'"
            minlength="12"
            maxlength="256"
            autocomplete="new-password"
            required
            :disabled="busy"
        /></label>
        <button type="button" class="btn small" :aria-pressed="showCreatePassword" :disabled="busy"
          @click="showCreatePassword = !showCreatePassword">{{ showCreatePassword ? '隐藏密码' : '显示密码' }}</button>
        <p class="subtitle">新成员首次登录必须修改密码。禁用账号会立即撤销其已有登录。</p>
        <button class="btn primary" :disabled="busy">添加成员</button>
      </form>
    </section>
  </div>
  <section class="section">
    <div class="section-head"><h2>最近操作记录</h2></div>
    <div class="table-scroll">
      <table class="data-table">
        <thead>
          <tr>
            <th>时间</th>
            <th>账号</th>
            <th>操作</th>
            <th>对象</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="event in audit" :key="event.id">
            <td>{{ new Date(event.at * 1000).toLocaleString() }}</td>
            <td>{{ event.username || '服务器管理' }}</td>
            <td>{{ event.action }}</td>
            <td>{{ event.target }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.password-editor { display: grid; gap: 10px; padding: 12px 0; }
.password-input, .password-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.password-input input { flex: 1; min-width: 180px; }
.password-editor p { margin: 0; }
</style>
