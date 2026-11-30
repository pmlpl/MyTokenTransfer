<template>
  <div class="playground-page">
    <PageHeader title="Playground" />

    <DataCard title="网关接入">
      <div class="info-line">
        <span class="k">
          <n-tag size="small" type="success" :bordered="false">固定</n-tag>
          <n-tag size="small" :bordered="false">OpenAI</n-tag>
        </span>
        <code class="url-code">{{ fixedUrl }}/v1</code>
        <n-button size="small" quaternary aria-label="复制固定地址" @click="copy(`${fixedUrl}/v1`)">
          <template #icon><n-icon :component="CopyOutline" /></template>
        </n-button>
      </div>
      <div class="info-line">
        <span class="k">
          <n-tag size="small" type="success" :bordered="false">固定</n-tag>
          <n-tag size="small" type="warning" :bordered="false">Anthropic</n-tag>
        </span>
        <code class="url-code">{{ fixedUrl }}</code>
        <n-button size="small" quaternary aria-label="复制固定地址" @click="copy(fixedUrl)">
          <template #icon><n-icon :component="CopyOutline" /></template>
        </n-button>
      </div>
      <div class="info-line">
        <span class="k">
          <n-tag size="small" :bordered="false">本机</n-tag>
          <n-tag size="small" :bordered="false">OpenAI</n-tag>
        </span>
        <code class="url-code">{{ baseUrl }}/v1</code>
        <n-button size="small" quaternary aria-label="复制本机地址" @click="copy(`${baseUrl}/v1`)">
          <template #icon><n-icon :component="CopyOutline" /></template>
        </n-button>
      </div>
      <div class="info-line">
        <span class="k">
          <n-tag size="small" :bordered="false">本机</n-tag>
          <n-tag size="small" type="warning" :bordered="false">Anthropic</n-tag>
        </span>
        <code class="url-code">{{ baseUrl }}</code>
        <n-button size="small" quaternary aria-label="复制本机地址" @click="copy(baseUrl)">
          <template #icon><n-icon :component="CopyOutline" /></template>
        </n-button>
      </div>
      <div class="info-line">
        <span class="k">API Key</span>
        <code>{{ gwToken || '加载中…' }}</code>
        <n-button size="small" quaternary aria-label="复制 API Key" @click="copy(gwToken)">
          <template #icon><n-icon :component="CopyOutline" /></template>
        </n-button>
      </div>
      <div class="info-line">
        <span class="k">鉴权</span>
        <code>Authorization: Bearer &lt;API Key&gt;（Anthropic 客户端同认 x-api-key）</code>
      </div>
      <div class="info-line">
        <span class="k">模型</span>
        <template v-if="models.length">
          <n-select
            v-model:value="selModel"
            :options="modelOptions"
            style="width: 280px"
            @update:value="onModelSelect"
          />
          <n-button size="small" quaternary aria-label="复制模型名" @click="copy(selModel)" :disabled="!selModel">
            <template #icon><n-icon :component="CopyOutline" /></template>
          </n-button>
        </template>
        <n-button v-else size="small" @click="$router.push('/channels')">创建通道</n-button>
      </div>
    </DataCard>

    <DataCard title="调试">
      <n-form inline label-placement="left" :show-feedback="false" class="param-row">
        <n-form-item label="模型">
          <n-select
            v-model:value="selModel"
            :options="modelOptions"
            placeholder="选择虚拟模型"
            style="width: 220px"
          />
        </n-form-item>
        <n-form-item v-if="!isImage" label="温度">
          <n-input-number v-model:value="temperature" :min="0" :max="2" :step="0.1" />
        </n-form-item>
        <n-form-item v-else label="端点">
          <n-radio-group v-model:value="imageVia" size="small">
            <n-radio-button value="images">images/generations</n-radio-button>
            <n-radio-button value="chat">chat 自动分发</n-radio-button>
          </n-radio-group>
        </n-form-item>
      </n-form>
      <n-form
        v-if="isImage && imageVia === 'images'"
        inline
        label-placement="left"
        :show-feedback="false"
        class="param-row"
      >
        <n-form-item label="尺寸">
          <n-select
            v-model:value="imgSize"
            :options="sizeOptions"
            tag
            filterable
            style="width: 168px"
          />
        </n-form-item>
        <n-form-item v-if="!isSensenova" label="张数">
          <n-input-number v-model:value="imgN" :min="1" :max="4" style="width: 88px" />
        </n-form-item>
        <template v-if="isSensenova">
          <n-form-item label="格式">
            <n-select v-model:value="imgFormat" :options="formatOptions" style="width: 92px" />
          </n-form-item>
          <n-form-item label="水印">
            <n-switch v-model:value="imgWatermark" size="small" />
          </n-form-item>
          <n-form-item label="润色">
            <n-switch v-model:value="imgPromptExtend" size="small" />
          </n-form-item>
          <n-form-item label="自修正">
            <n-switch v-model:value="imgSelfCorrection" size="small" />
          </n-form-item>
        </template>
      </n-form>
      <n-form
        v-if="isImage && isSensenova"
        inline
        label-placement="left"
        :show-feedback="false"
        class="param-row"
        style="margin-top: 12px"
      >
        <n-form-item label="参考图">
          <n-upload
            v-model:file-list="refFileList"
            :max="5"
            list-type="image-card"
            accept="image/png,image/jpeg,image/webp"
            :default-upload="false"
            @change="onRefChange"
          />
        </n-form-item>
        <span class="ref-hint">最多 5 张，第 1 张为主编辑图；上传后即图生图</span>
      </n-form>
      <n-input
        v-model:value="inputMessage"
        type="textarea"
        :rows="3"
        :placeholder="isImage ? (refImageCount ? '编辑指令（怎样修改参考图）' : '图片描述（prompt）') : '输入消息'"
        style="margin-top: 12px"
      />
      <div style="margin-top: 12px">
        <n-button type="primary" :loading="sending" @click="send">发送</n-button>
      </div>

      <div v-if="reply" class="reply">
        <div class="reply-head">
          <span>回复</span>
          <span class="meta" v-if="imgUrls.length">{{ imgUrls.length }} 张 · {{ latency }}ms</span>
          <span class="meta" v-else-if="usage">
            {{ usage.prompt_tokens }} + {{ usage.completion_tokens }} tokens · {{ latency }}ms
          </span>
        </div>
        <div v-if="imgUrls.length" class="reply-images">
          <div v-for="u in imgUrls" :key="u" class="img-item">
            <img :src="u" alt="生成的图片" />
            <n-button size="tiny" :loading="downloading === u" @click="download(u)">下载</n-button>
          </div>
        </div>
        <div v-if="textReply" class="reply-body">{{ textReply }}</div>
        <div class="meta" v-if="lastLog">
          <span v-if="imgUrls.length">生图渠道 · 经 chat 入口自动分发 · </span>
          key #{{ lastLog.key_id }} · T{{ lastLog.tier_order }} 层 ·
          <a class="log-link" @click="$router.push('/logs')">调用日志</a>
          <n-button v-if="imgUrls.length" size="tiny" quaternary @click="copy(imgUrls.join('\n'))">
            复制图片链接
          </n-button>
        </div>
      </div>
      <n-alert v-if="err" type="error" :show-icon="true" style="margin-top: 12px">
        {{ err }}
      </n-alert>
    </DataCard>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, onMounted } from 'vue'
import {
  NButton, NInput, NInputNumber, NSelect, NForm, NFormItem,
  NTag, NAlert, NIcon, NRadioGroup, NRadioButton, NSwitch, NUpload,
  useMessage, type SelectOption, type UploadFileInfo,
} from 'naive-ui'
import { CopyOutline } from '@vicons/ionicons5'
import { api, type CallLogItem } from '@/api'
import PageHeader from '@/design/components/PageHeader.vue'
import DataCard from '@/design/components/DataCard.vue'

// 固定接入地址（根，不带 /v1）：Tailscale 虚拟网络 IP，不随物理网络（WiFi/热点）变化
// 走 http + IP：不用 ts.net 域名 —— HTTPS 证书那套（tailscale serve）要额外
// 绑定 443、且经反向代理时跳转会掉 scheme，对自用网关不划算。
// OpenAI 客户端拼 /v1；Anthropic SDK 自己拼 /v1/messages，base 不能带 /v1。
const fixedUrl = 'http://100.83.19.7:8085'

// 当前网络入口：跟随浏览器访问来源（dev=vite 5175，prod=nginx 8085）
const baseUrl = window.location.origin

// type 由网关 /v1/models 下发（chat / image），前端不再抄一份生图特征词表
interface ModelMeta {
  id: string
  type: 'chat' | 'image'
}

const gwToken = ref('')
const models = ref<ModelMeta[]>([])
const selModel = ref('')
const temperature = ref(0.7)
const inputMessage = ref('')
const sending = ref(false)
const reply = ref('')
const usage = ref<{ prompt_tokens: number; completion_tokens: number } | null>(null)
const latency = ref(0)
const lastLog = ref<CallLogItem | null>(null)
const err = ref('')
const message = useMessage()

// 生图参数
const imageVia = ref<'images' | 'chat'>('images')
const imgSize = ref('1024x1024')
const imgN = ref(1)
const imgFormat = ref('png')
const imgWatermark = ref(false)
const imgPromptExtend = ref(true)
const imgSelfCorrection = ref(true)
// 图生图参考图（最多 5 张，第 1 张为主编辑图）。浏览器本地读成 data URL，
// 不经过任何第三方；发送时随 images[].image_url 直传网关
const refFileList = ref<UploadFileInfo[]>([])
const downloading = ref('')

const sizeOptions = [
  { label: 'auto（上游默认）', value: 'auto' },
  { label: '512 × 512', value: '512x512' },
  { label: '1024 × 1024', value: '1024x1024' },
  { label: '2048 × 2048 2K', value: '2048x2048' },
  { label: '2720 × 1536 16:9', value: '2720x1536' },
  { label: '1536 × 2720 9:16', value: '1536x2720' },
  { label: '4096 × 4096 4K', value: '4096x4096' },
]
const formatOptions = [
  { label: 'png', value: 'png' },
  { label: 'jpeg', value: 'jpeg' },
  { label: 'webp', value: 'webp' },
]

const modelOptions = computed<SelectOption[]>(() =>
  models.value.map((m) => ({ label: m.id, value: m.id })),
)

const selectedType = computed<'chat' | 'image'>(
  () => models.value.find((m) => m.id === selModel.value)?.type ?? 'chat',
)
const isImage = computed(() => selectedType.value === 'image')
// 商汤 U 系列独有的参数（watermark / prompt_extend / self_correction / output_format），
// 且 n 只支持 1。别的生图模型收到这些字段可能直接 400，所以按厂商分组显示。
const isSensenova = computed(() => selModel.value.toLowerCase().includes('sensenova-u'))

// 生图渠道经 /chat/completions 分发时，网关返回的是 chat.completion，
// 图片被塞在 message.content 的 markdown 里（![image](url)）。
// 不解析的话这里只会显示一串字面量，看不出到底成没成。
function extractImageUrls(text: string): string[] {
  const re = /!\[[^\]]*\]\(([^)]+)\)/g
  return [...text.matchAll(re)].map((m) => m[1])
}

function stripImageMarkdown(text: string): string {
  return text.replace(/!\[[^\]]*\]\(([^)]+)\)/g, '').trim()
}

const imgUrls = computed<string[]>(() => (reply.value ? extractImageUrls(reply.value) : []))
const textReply = computed<string>(() => (reply.value ? stripImageMarkdown(reply.value) : ''))
const refImageCount = computed(
  () => refFileList.value.filter((f) => f.status !== 'removed' && f.file).length,
)

/** File → data URL：n-upload 的 image-card 缩略图与参考图载荷共用。 */
function fileToDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsDataURL(file)
  })
}

function onRefChange({ fileList }: { fileList: UploadFileInfo[] }) {
  // 给新文件补上 data URL（缩略图渲染用）；发送时兜底重读，不依赖这里完成
  for (const f of fileList) {
    if (f.file && !f.url) {
      fileToDataUrl(f.file).then((u) => { f.url = u }).catch(() => {})
    }
  }
}

async function readRefImages(): Promise<string[]> {
  const urls: string[] = []
  for (const f of refFileList.value) {
    if (f.status === 'removed' || !f.file) continue
    urls.push(f.url && f.url.startsWith('data:') ? f.url : await fileToDataUrl(f.file))
  }
  return urls
}

function onModelSelect(val: string) {
  selModel.value = val
}

async function loadModels() {
  try {
    const r = await api.gateway.models(gwToken.value)
    models.value = (r?.data || []).map((x: { id: string; type?: string }) => ({
      id: x.id,
      type: x.type === 'image' ? 'image' : 'chat',
    }))
    if (models.value.length && !selModel.value) selModel.value = models.value[0].id
  } catch {
    // 拦截器已提示
  }
}

async function send() {
  if (!selModel.value) {
    message.warning('请选择模型')
    return
  }
  if (!inputMessage.value.trim()) {
    message.warning(isImage.value ? '请输入图片描述' : '请输入消息')
    return
  }
  sending.value = true
  reply.value = ''
  err.value = ''
  usage.value = null
  lastLog.value = null
  const t0 = performance.now()
  try {
    if (isImage.value && imageVia.value === 'images') {
      const body: Record<string, unknown> = {
        model: selModel.value,
        prompt: inputMessage.value.trim(),
        size: imgSize.value,
        n: isSensenova.value ? 1 : imgN.value,
        response_format: 'url',
      }
      if (isSensenova.value) {
        body.output_format = imgFormat.value
        body.watermark = imgWatermark.value
        body.prompt_extend = imgPromptExtend.value
        body.self_correction = imgSelfCorrection.value
      }
      const refImages = await readRefImages()
      // 带参考图 → 图生图（/v1/images/edits），第 1 张为主编辑图
      const r = refImages.length
        ? await api.gateway.imageEdits(
            { ...body, images: refImages.map((u) => ({ image_url: u })) },
            gwToken.value,
          )
        : await api.gateway.images(body, gwToken.value)
      latency.value = Math.round(performance.now() - t0)
      // 统一折成 markdown，复用下面同一套解析/渲染/下载逻辑
      const urls = (r?.data || [])
        .map((x: { url?: string; b64_json?: string }) =>
          x.url || (x.b64_json ? `data:image/png;base64,${x.b64_json}` : ''),
        )
        .filter(Boolean) as string[]
      reply.value = urls.length
        ? urls.map((u) => `![image](${u})`).join('\n')
        : '(未返回图片)'
    } else {
      // 生图渠道 + 参考图：发多模态消息，网关识别 image_url 段自动转图生图
      const refImages = isImage.value ? await readRefImages() : []
      const content = refImages.length
        ? [
            { type: 'text', text: inputMessage.value.trim() },
            ...refImages.map((u) => ({ type: 'image_url', image_url: { url: u } })),
          ]
        : inputMessage.value
      const r = await api.gateway.chat(
        {
          model: selModel.value,
          messages: [{ role: 'user', content }],
          temperature: temperature.value,
          stream: false,
        },
        gwToken.value,
      )
      latency.value = Math.round(performance.now() - t0)
      reply.value = r?.choices?.[0]?.message?.content ?? JSON.stringify(r)
      usage.value = r?.usage ?? null
    }
    const logs = await api.logs.list({ limit: 1 })
    lastLog.value = logs.items[0] ?? null
  } catch (e: unknown) {
    latency.value = Math.round(performance.now() - t0)
    const resp = (e as { response?: { data?: { error?: { message?: string }; detail?: string } } })
      ?.response?.data
    err.value = resp?.error?.message || resp?.detail || '请求失败（详见后端日志）'
  } finally {
    sending.value = false
  }
}

/** 真下载：data: 直接解 blob；上游 CDN 不开 CORS，走网关代取。 */
async function download(url: string) {
  downloading.value = url
  try {
    const blob = url.startsWith('data:')
      ? await (await fetch(url)).blob()
      : await api.gateway.downloadImage(url, gwToken.value)
    const href = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = href
    a.download = url.startsWith('data:')
      ? `image-${Date.now()}.png`
      : url.split('?')[0].split('/').pop() || `image-${Date.now()}.png`
    document.body.appendChild(a)
    a.click()
    a.remove()
    setTimeout(() => URL.revokeObjectURL(href), 1000)
  } catch {
    message.error('下载失败（可改用「复制图片链接」在新标签打开）')
  } finally {
    downloading.value = ''
  }
}

async function copy(text: string) {
  if (!text) return
  try {
    // navigator.clipboard 只在安全上下文（https 或 localhost）存在。
    // 经 Tailscale 用 http://100.x.x.x:8085 访问时它是 undefined，
    // 直接调用会抛错 → 用户看到"复制失败"。此时退回 execCommand。
    if (window.isSecureContext && navigator.clipboard) {
      await navigator.clipboard.writeText(text)
    } else {
      fallbackCopy(text)
    }
    message.success('已复制')
  } catch {
    message.error('复制失败')
  }
}

/** 非安全上下文的兜底：临时 textarea + execCommand('copy')。 */
function fallbackCopy(text: string) {
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  // 必须留在文档内且可见，否则 iOS/部分浏览器 select() 无效；用 fixed 移出视口
  ta.style.position = 'fixed'
  ta.style.top = '-9999px'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  ta.setSelectionRange(0, text.length)
  const ok = document.execCommand('copy')
  document.body.removeChild(ta)
  if (!ok) throw new Error('execCommand copy failed')
}

onMounted(async () => {
  const s = await api.settings.get()
  gwToken.value = s.gateway_token
  await loadModels()
})
</script>

<style scoped>
.playground-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.info-line {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.info-line .k {
  color: var(--app-text-secondary, #64748b);
  min-width: 70px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  gap: 4px;
}
.info-line code {
  background: var(--app-hover-bg, #f5f7fa);
  padding: 2px 8px;
  border-radius: 4px;
  word-break: break-all;
  font-family: 'FiraCode', monospace;
}
.info-line .url-code {
  flex: 1;
  min-width: 120px;
  word-break: break-all;
  white-space: normal;
}
.log-link {
  color: var(--app-brand, #4f7cff);
  cursor: pointer;
}
.reply {
  margin-top: 16px;
  border-top: 1px solid var(--app-border, #eee);
  padding-top: 12px;
}
.reply-head {
  display: flex;
  justify-content: space-between;
  margin-bottom: 8px;
  font-weight: 600;
}
.reply-body {
  white-space: pre-wrap;
  background: var(--app-hover-bg, #f5f7fa);
  padding: 12px;
  border-radius: 6px;
  line-height: 1.6;
  font-family: 'FiraCode', monospace;
}
.reply-images img {
  display: block;
  max-width: 100%;
  border-radius: 8px;
  margin-bottom: 8px;
  border: 1px solid var(--app-border, #eee);
}
.param-row :deep(.n-form-item) {
  margin-right: 16px;
  margin-bottom: 0;
}
.img-item {
  margin-bottom: 14px;
}
.img-item img {
  max-height: 520px;
  object-fit: contain;
}
.meta {
  color: var(--app-text-secondary, #64748b);
  font-size: 12px;
  margin-top: 8px;
}
.ref-hint {
  font-size: 12px;
  color: var(--app-text-secondary, #64748b);
  align-self: center;
}
</style>
