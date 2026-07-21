// 领域中文名映射表 —— 仅用于显示。
// 后端 domain 名为小写字母数字（如 sse/futures），存库与接口传参仍用原始 ASCII，
// 此表只在前端渲染时把 ASCII 名转成中文业务领域名。未知域名回退为原名。
// 用户在"新建业务领域"时填写的中文显示名会保存在 localStorage，优先级高于此表。
export const DOMAIN_LABELS: Record<string, string> = {
  sse: '上交所',
  szse: '深交所',
  cffex: '中金所',
  shfe: '上期所',
  dce: '大商所',
  czce: '郑商所',
  ine: '上海能源',
  futures: '期货业务',
  fund: '基金业务',
  bond: '债券业务',
  option: '期权业务',
  otc: '场外业务',
  margin: '融资融券',
  clearance: '清算交收',
  account: '账户管理',
  risk: '风险管理',
  compliance: '合规管理',
}

const CUSTOM_LABEL_KEY = 'kb_domain_labels'

function loadCustomLabels(): Record<string, string> {
  try {
    const raw = localStorage.getItem(CUSTOM_LABEL_KEY)
    return raw ? (JSON.parse(raw) as Record<string, string>) : {}
  } catch {
    return {}
  }
}

/** 为用户自建领域登记中文显示名（仅前端持久化，不影响后端 domain 名）。 */
export function setDomainLabel(domain: string, label: string) {
  if (!domain) return
  const all = loadCustomLabels()
  all[domain] = label
  try {
    localStorage.setItem(CUSTOM_LABEL_KEY, JSON.stringify(all))
  } catch {
    /* ignore quota errors */
  }
}

/** 删除领域时一并清理自定义中文名。 */
export function removeDomainLabel(domain: string) {
  const all = loadCustomLabels()
  delete all[domain]
  try {
    localStorage.setItem(CUSTOM_LABEL_KEY, JSON.stringify(all))
  } catch {
    /* ignore */
  }
}

export function domainLabel(domain?: string): string {
  if (!domain) return ''
  const custom = loadCustomLabels()
  return custom[domain] || DOMAIN_LABELS[domain] || domain
}

// 领域匹配关键词：全称 > 简称 > 别名，按命中关键词长度（最具体）优先。
// 用于文件入库时按文件名自动推断目标域。
export const DOMAIN_KEYWORDS: Record<string, string[]> = {
  sse: ['上海证券交易所', '上交所', '沪市', '上海证券', 'sse'],
  szse: ['深圳证券交易所', '深交所', '深市', '深圳证券', 'szse'],
  cffex: ['中国金融期货交易所', '中金所', '中国金融期货', '中金', 'cffex'],
  shfe: ['上海期货交易所', '上期所', '上海期货', 'shfe'],
  dce: ['大连商品交易所', '大商所', '大连商品', 'dce'],
  czce: ['郑州商品交易所', '郑商所', '郑州商品', 'czce'],
  ine: ['上海国际能源交易中心', '上海能源', 'ine'],
  futures: ['期货业务', '期货'],
  fund: ['基金业务', '基金'],
  bond: ['债券业务', '债券'],
  option: ['期权业务', '期权'],
  otc: ['场外业务', '场外'],
  margin: ['融资融券', '两融'],
  clearance: ['清算交收', '清算', '交收'],
  account: ['账户管理', '账户', '账号'],
  risk: ['风险管理', '风险'],
  compliance: ['合规管理', '合规'],
}

/**
 * 按文件名在「已存在的领域」里推断目标域：取命中关键词最长（最具体）者。
 * 自建领域：把它的中文显示名（custom label）也并入关键词参与匹配。
 * 「最长关键词命中」解决子串歧义：`深圳证券交易所交易规则` 命中 szse 的「深圳证券交易所」，
 * 不会被别的域抢；`中国金融期货交易所规则` 命中 cffex 全称而非 futures 的「期货」。
 */
export function guessDomainByFilename(name: string, available: string[]): string | undefined {
  if (!name || !available.length) return undefined
  const lower = name.toLowerCase()
  let best: { domain: string; len: number } | null = null
  for (const d of available) {
    const kws = [...(DOMAIN_KEYWORDS[d] || []), domainLabel(d)]
    for (const kw of kws) {
      if (!kw) continue
      const k = kw.toLowerCase()
      if (lower.includes(k) && (!best || kw.length > best.len)) best = { domain: d, len: kw.length }
    }
  }
  return best?.domain
}