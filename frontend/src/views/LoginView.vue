<script setup lang="ts">
import { computed, ref } from 'vue';
import { ChevronDown, Eye, EyeOff, Pause, Play, X } from '@lucide/vue';
import LoginWhale from '../components/LoginWhale.vue';
import { request } from '../api/client';
import { errorMessage } from '../utils/display';
import { useAuth } from '../composables/useAuth';

const { refreshAuth } = useAuth();
const accountKey = 'jiwu.login.account';
function storedAccount() {
  try {
    return localStorage.getItem(accountKey) || '';
  } catch {
    return '';
  }
}
const username = ref(storedAccount());
const password = ref('');
const remember = ref(!!username.value);
const reveal = ref(false);
const busy = ref(false);
const error = ref('');
const paused = ref(window.matchMedia('(prefers-reduced-motion: reduce)').matches);
const language = ref('zh-CN');
const en = computed(() => language.value === 'en');
const dialog = ref<HTMLDialogElement>();
const messages = computed(() => ({
  help: en.value
    ? [
        'Help center',
        'Use the team account assigned by your administrator. Check your keyboard language and Caps Lock. If this is your first login, you may be asked to change your password.',
      ]
    : [
        '帮助中心',
        '请使用管理员分配的团队账号登录。若登录失败，请检查输入法和大小写。首次使用临时密码登录后，请按提示修改密码。',
      ],
  reset: en.value
    ? [
        'Forgot password?',
        'Ask your team administrator to reset your password. Sign in with the temporary password, then set a new one.',
      ]
    : [
        '忘记密码？',
        '请联系团队管理员重置密码。使用管理员提供的临时密码登录后，按提示设置新密码。',
      ],
  wecom: en.value
    ? ['WeCom', 'WeCom sign-in is not enabled. Use your team account and password.']
    : ['企业微信', '暂未开通企业微信登录，请使用团队账号和密码登录。'],
  terms: en.value
    ? [
        'Terms of use',
        'This workspace is for authorized team members. Use your own account and follow your team’s rules for product and store data.',
      ]
    : [
        '服务条款',
        '本商品库仅供获授权的团队成员使用。请使用本人账号，按团队授权范围管理商品和店铺资料。',
      ],
  privacy: en.value
    ? [
        'Privacy policy',
        'A session cookie keeps you signed in. Remember account stores only your username on this browser. Uncheck it to remove the saved name.',
      ]
    : [
        '隐私政策',
        '系统使用会话 Cookie 保持登录状态。勾选“记住账号”只会在本浏览器保存账号名，不保存密码。取消勾选即可移除已记住的账号。',
      ],
}));
const topic = ref<keyof typeof messages.value>('help');
function showInfo(key: keyof typeof messages.value) {
  topic.value = key;
  dialog.value?.showModal();
}
function saveAccount(name: string) {
  try {
    if (name) localStorage.setItem(accountKey, name);
    else localStorage.removeItem(accountKey);
  } catch {
    // Login still works when browser storage is disabled.
  }
}
async function login() {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    await refreshAuth();
    await request('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: username.value, password: password.value }),
    });
    saveAccount(remember.value ? username.value.trim() : '');
    password.value = '';
    window.location.replace('/#/products');
    window.location.reload();
  } catch (reason) {
    error.value = errorMessage(reason);
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="login-page" :lang="language">
    <section class="ocean" :class="{ paused }">
      <LoginWhale :paused="paused" />
      <div class="brand">
        <span class="brand-mark">
          <svg width="24" height="24" viewBox="0 0 24 24" aria-hidden="true">
            <path fill="#111e31" d="M2 7 12 2l10 5-10 5z" />
            <path
              d="m3 11 9 4.5 9-4.5M3 15.5l9 4.5 9-4.5"
              fill="none"
              stroke="#57729a"
              stroke-width="1.9"
              stroke-linejoin="round"
            />
          </svg>
        </span>
        集物 <span class="brand-en">PRODUCT LIBRARY</span>
      </div>
      <div class="slogan">
        <strong>{{ en ? 'One library, seamless flow' : '万物汇聚，从容流转' }}</strong>
        <p>{{ en ? 'JIWU · Your team’s product library' : '集物 · 团队商品数字资产库' }}</p>
      </div>
      <button
        type="button"
        class="motion"
        @click="paused = !paused"
        :aria-label="
          paused ? (en ? 'Play background' : '播放背景') : en ? 'Pause background' : '暂停背景'
        "
      >
        <component :is="paused ? Play : Pause" :size="15" fill="currentColor" />
      </button>
    </section>
    <section class="access">
      <div class="tools">
        <button type="button" @click="showInfo('help')">
          {{ en ? 'Help center' : '帮助中心' }}
        </button>
        <label class="language">
          <select v-model="language" :aria-label="en ? 'Language' : '语言'">
            <option value="zh-CN">简体中文</option>
            <option value="en">English</option>
          </select>
          <ChevronDown :size="14" />
        </label>
      </div>
      <div class="panel">
        <div class="intro">
          <span>JIWU / PRODUCT LIBRARY</span>
          <h1>{{ en ? 'Sign in to Jiwu' : '登录商品库' }}</h1>
          <p>
            {{
              en
                ? 'Use the team account provided by your administrator'
                : '使用管理员分配的团队账号登录'
            }}
          </p>
        </div>
        <form @submit.prevent="login">
          <label for="login-user">{{ en ? 'Account' : '账号' }}</label>
          <input
            id="login-user"
            v-model="username"
            name="username"
            class="entry"
            autocomplete="username"
            :placeholder="en ? 'Enter your team account' : '请输入团队账号'"
            required
            maxlength="64"
            :disabled="busy"
          />
          <label for="login-pass">{{ en ? 'Password' : '密码' }}</label>
          <div class="password">
            <input
              id="login-pass"
              v-model="password"
              name="password"
              class="entry"
              :type="reveal ? 'text' : 'password'"
              :placeholder="en ? 'Enter your password' : '请输入密码'"
              autocomplete="current-password"
              required
              maxlength="256"
              :disabled="busy"
            />
            <button
              type="button"
              :aria-label="
                reveal ? (en ? 'Hide password' : '隐藏密码') : en ? 'Show password' : '显示密码'
              "
              @click="reveal = !reveal"
            >
              <component :is="reveal ? EyeOff : Eye" :size="19" stroke-width="1.7" />
            </button>
          </div>
          <div class="options">
            <label
              ><input
                type="checkbox"
                v-model="remember"
                :disabled="busy"
                @change="!remember && saveAccount('')"
              />{{ en ? 'Remember account' : '记住账号' }}</label
            >
            <button type="button" @click="showInfo('reset')">
              {{ en ? 'Forgot password?' : '忘记密码?' }}
            </button>
          </div>
          <p v-if="error" class="login-error" role="alert">{{ error }}</p>
          <button class="submit" type="submit" :disabled="busy">
            {{ busy ? (en ? 'Signing in…' : '正在登录…') : en ? 'Sign in' : '登录' }}
          </button>
        </form>
        <div class="divider">{{ en ? 'Or sign in with' : '或通过以下方式快捷登录' }}</div>
        <button type="button" class="wecom" @click="showInfo('wecom')">
          <svg width="23" height="22" viewBox="0 0 26 24" aria-hidden="true">
            <path
              fill="none"
              stroke="#2488c9"
              stroke-width="1.9"
              d="M20.3 12.7C22 4 10.9.9 5.5 6 2 9 2 13.5 5.8 16.4L4.9 20l4-1.7c1.8.5 3.9.4 5.5 0"
            />
            <path fill="#25b49c" d="m19 11 3 5-3 1-2-2z" />
            <path fill="#f6ae3d" d="m19 16 5-1-4 6-2-3z" />
            <path fill="#3286de" d="m14 15 5 1 1 5z" />
          </svg>
          {{ en ? 'WeCom' : '企业微信' }}
        </button>
      </div>
      <footer>
        <div>
          {{ en ? 'By signing in, you agree to the ' : '登录即代表您已同意'
          }}<button type="button" @click="showInfo('terms')">
            {{ en ? 'Terms of use' : '《服务条款》' }}</button
          >{{ en ? ' and ' : ' 与 '
          }}<button type="button" @click="showInfo('privacy')">
            {{ en ? 'Privacy policy' : '《隐私政策》' }}
          </button>
        </div>
        <p>© {{ new Date().getFullYear() }} 集物 · JIWU. All rights reserved.</p>
      </footer>
    </section>
    <dialog ref="dialog" aria-labelledby="info-title" @click.self="dialog?.close()">
      <div>
        <button
          type="button"
          class="close"
          :aria-label="en ? 'Close' : '关闭'"
          @click="dialog?.close()"
        >
          <X :size="19" />
        </button>
        <h2 id="info-title">{{ messages[topic][0] }}</h2>
        <p>{{ messages[topic][1] }}</p>
      </div>
    </dialog>
  </div>
</template>

<style scoped>
.login-page {
  --muted-login: #697386;
  --navy: #11192a;
  --spacing: clamp(15px, 3vh, 26px);
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  min-height: 100vh;
  min-height: 100svh;
  color: var(--navy);
  background: #fff;
  font-size: 15px;
  line-height: 1.5;
}
button {
  padding: 0;
  border: 0;
  background: none;
  color: inherit;
}
p,
h1,
h2 {
  margin: 0;
}
.ocean {
  position: relative;
  isolation: isolate;
  overflow: hidden;
  background: #22788b;
  color: white;
}
.ocean::before,
.ocean::after {
  content: '';
  position: absolute;
  inset: 0;
  pointer-events: none;
}
.ocean::before {
  background: url('../assets/login-ocean.webp') center / cover;
  inset: -3%;
  animation: currents 24s ease-in-out infinite;
}
@keyframes currents {
  0%,
  100% {
    transform: translate(1.8%, -1.8%);
  }
  45% {
    transform: translate(-2%, 2%) scale(1.02);
  }
}
.paused::before {
  animation-play-state: paused;
}
.ocean::after {
  background:
    linear-gradient(135deg, #0736533b, transparent 35%),
    linear-gradient(0deg, #053e54ad, transparent 30%);
}
.brand,
.motion,
.slogan {
  position: absolute;
  z-index: 1;
}
.brand {
  display: flex;
  align-items: center;
  top: 4.6%;
  left: 5%;
  gap: 14px;
  font-size: 21px;
  font-weight: 600;
  white-space: nowrap;
}
.brand-mark {
  background: white;
  width: 42px;
  height: 42px;
  border-radius: 9px;
  display: grid;
  place-items: center;
}
.brand-en {
  padding-left: 13px;
  border-left: 1px solid #ffffff59;
  font:
    14px/1 'SFMono-Regular',
    Menlo,
    monospace;
  letter-spacing: 1px;
  color: #ffffffdb;
}
.slogan {
  left: 6.3%;
  bottom: 5%;
  right: 12%;
  text-shadow: 0 2px 10px #06425e36;
}
.slogan strong {
  font-size: clamp(26px, 3.05vw, 56px);
  font-weight: 600;
  letter-spacing: 0.025em;
}
.slogan p {
  color: #ffffffe0;
  margin-top: 5px;
  font-size: clamp(15px, 1.54vw, 24px);
  letter-spacing: 0.03em;
}
.motion {
  display: grid;
  place-items: center;
  right: 5%;
  bottom: 5%;
  width: 39px;
  height: 39px;
  border-radius: 50%;
  background: #ffffff35;
  border: 1px solid #ffffff57;
}
.motion:hover {
  background: #ffffff50;
}
.access {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: space-between;
  padding: clamp(18px, 5.6vh, 50px) 6% clamp(16px, 4.2vh, 40px);
  gap: 24px;
}
.tools,
.language,
.options,
.options label,
.divider,
.wecom {
  display: flex;
  align-items: center;
}
.tools {
  color: var(--muted-login);
  gap: 26px;
  align-self: flex-end;
}
.language {
  position: relative;
}
select {
  appearance: none;
  padding: 2px 19px 2px 0;
  background: none;
  color: inherit;
  border: 0;
  cursor: pointer;
}
.language svg {
  position: absolute;
  right: 0;
  pointer-events: none;
}
.panel {
  width: min(100%, 398px);
}
.intro,
footer {
  text-align: center;
}
.intro span {
  color: #4f5c6a;
  background: #f6f7f8;
  border-radius: 5px;
  display: inline-block;
  padding: 4px 13px;
  font:
    500 13px/1.4 Arial,
    sans-serif;
  letter-spacing: 0.055em;
}
h1 {
  margin: clamp(10px, 2.2vh, 22px) 0 6px;
  font-size: 29px;
  color: var(--navy);
  line-height: 1.35;
  letter-spacing: 0.015em;
}
.intro p {
  color: var(--muted-login);
}
form {
  margin-top: clamp(18px, 3.6vh, 34px);
}
form > label {
  display: block;
  margin-bottom: 6px;
  font-weight: 550;
  color: #293448;
}
.entry,
.wecom,
.submit {
  width: 100%;
  height: 43px;
  border: 1px solid #dce0e6;
  border-radius: 8px;
  background: #fff;
  box-shadow: 0 1px 3px rgb(17 25 42 / 5%);
}
.entry {
  padding: 0 13px;
  color: var(--navy);
}
.entry::placeholder {
  color: #99a2b1;
}
.entry:focus {
  outline: none;
  border-color: #6387ba;
  box-shadow: 0 0 0 3px #5783be1c;
}
#login-user {
  margin-bottom: var(--spacing);
}
.password {
  position: relative;
}
.password .entry {
  padding-right: 46px;
}
.password button {
  display: grid;
  place-items: center;
  width: 45px;
  position: absolute;
  right: 0;
  inset-block: 0;
  color: #7b8796;
}
.options {
  justify-content: space-between;
  margin: calc(var(--spacing) - 2px) 0 var(--spacing);
  font-size: 14px;
}
.options label {
  gap: 8px;
  color: #465268;
  cursor: pointer;
}
.options input {
  margin: 0;
  width: 17px;
  height: 17px;
  cursor: pointer;
  accent-color: var(--navy);
}
.options input:not(:checked) {
  appearance: none;
  border: 1px solid #bbc3d0;
  border-radius: 4px;
  box-shadow: 0 1px 2px #11192a0d;
}
.options button,
footer button {
  color: #385b99;
}
.options button:hover,
.tools button:hover,
footer button:hover {
  text-decoration: underline;
}
.submit {
  font-weight: 500;
  background: var(--navy);
  border-color: var(--navy);
  color: #fff;
}
.submit:enabled:hover {
  background: #23334f;
}
.divider {
  margin: var(--spacing) 0 calc(var(--spacing) - 4px);
  gap: 13px;
  color: #818b9c;
  font-size: 13px;
}
.divider::before,
.divider::after {
  content: '';
  flex: 1;
  height: 1px;
  background: #e6e8ec;
}
.wecom {
  justify-content: center;
  gap: 8px;
  color: #253043;
  font-weight: 500;
}
.wecom:hover {
  background: #f7faff;
  border-color: #aabacf;
}
footer {
  color: #778297;
  font-size: 13px;
}
footer p {
  color: #909aab;
  margin-top: 8px;
}
.login-error {
  color: #b02626;
  margin: 0 0 12px;
  font-size: 14px;
}
dialog {
  padding: 0;
  border: 0;
  border-radius: 15px;
  width: min(392px, 90vw);
  color: var(--navy);
}
dialog::backdrop {
  background: #091b3473;
}
dialog > div {
  padding: 28px;
}
dialog h2 {
  font-size: 20px;
}
dialog p {
  color: #485871;
  margin-top: 14px;
  line-height: 1.8;
}
.close {
  display: grid;
  place-items: center;
  position: absolute;
  right: 15px;
  top: 17px;
  width: 38px;
  height: 38px;
}
@media (max-height: 710px) {
  .access {
    padding-block: 18px;
    gap: 16px;
  }
  .login-page {
    --spacing: 15px;
  }
  form {
    margin-top: 18px;
  }
}
@media (max-width: 760px) {
  .login-page {
    grid-template-columns: 1fr;
    grid-template-rows: clamp(145px, 24svh, 230px) auto;
    --spacing: 17px;
  }
  .brand {
    top: 16px;
    left: 6%;
    font-size: 17px;
    gap: 9px;
  }
  .brand-mark {
    width: 33px;
    height: 33px;
  }
  .brand-en {
    display: none;
  }
  .slogan {
    left: 6%;
    bottom: 12px;
  }
  .slogan strong {
    font-size: 20px;
  }
  .slogan p {
    display: none;
  }
  .motion {
    bottom: 10px;
    width: 34px;
    height: 34px;
  }
  .ocean::after {
    background:
      linear-gradient(90deg, #06324972, transparent 60%),
      linear-gradient(0deg, #06324977, transparent 35%);
  }
  .access {
    padding-block: 15px 22px;
    gap: 20px;
  }
  .tools {
    font-size: 14px;
  }
  .intro h1 {
    font-size: 25px;
    margin-top: 9px;
  }
  .intro p {
    font-size: 14px;
  }
  form {
    margin-top: 18px;
  }
  .entry {
    font-size: 16px;
  }
  footer {
    font-size: 12px;
  }
}
</style>
