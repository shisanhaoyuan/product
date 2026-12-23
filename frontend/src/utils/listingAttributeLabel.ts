// Display names only. Keep Walmart's exact keys for schema lookup and submission.
const names: Record<string, string> = {
  pickupType: '拾音器类型', pickupConfiguration: '拾音器配置', scaleLength: '有效弦长',
  series: '系列', skillLevel: '适用水平', style: '风格', volts: '电压', voltage: '电压',
  stringInstrumentBodyShape: '琴身形状', stringInstrumentBodyType: '琴身类型',
  stringInstrumentBodyMaterial: '琴身材质', stringInstrumentBridgeType: '琴桥类型',
  stringInstrumentFingerboardMaterial: '指板材质', stringInstrumentNeckShape: '琴颈形状',
  stringInstrumentNeckType: '琴颈类型', stringInstrumentNeckWidth: '琴颈宽度',
  stringInstrumentNeckMaterial: '琴颈材质', stringInstrumentNutMaterial: '上弦枕材质',
  stringInstrumentNutWidth: '上弦枕宽度', stringInstrumentSoundboardMaterial: '共鸣板材质',
  numberOfFrets: '品数', numberOfStrings: '弦数', stringMaterial: '琴弦材质',
  guitarType: '吉他类型', instrumentType: '乐器类型', handedness: '惯用手',
  color: '颜色', colour: '颜色', baseColor: '基础颜色', baseColour: '基础颜色',
  size: '尺寸', material: '材质', finish: '饰面', shape: '形状', pattern: '图案',
  theme: '主题', condition: '商品状况', sizeType: '尺码类型', sizeCategory: '尺码分类',
  fabric: '面料', fit: '版型', shoeSize: '鞋码', shoeWidth: '鞋宽', clothingSize: '服装尺码',
  colorFamily: '色系', colorName: '颜色名称', sizeName: '尺寸名称', design: '设计',
  length: '长度', height: '高度', width: '宽度', depth: '深度', diameter: '直径',
  thickness: '厚度', weight: '重量', capacity: '容量', volume: '容积', configuration: '配置',
  powerSource: '供电方式', wattage: '功率', watts: '功率', orientation: '朝向',
  mountingType: '安装方式', installationType: '安装类型', roomType: '房间类型',
  compatibleDevices: '兼容设备', compatibility: '兼容性', scent: '香型', flavor: '口味',
};

const parts: Record<string, string> = {
  interior: '内部', exterior: '外部', frame: '框架', cabinet: '柜体', handle: '把手',
  base: '底座', leg: '支腿', seat: '座面', cushion: '坐垫', back: '靠背', cover: '外罩',
  tableTop: '桌面', tabletop: '桌面', top: '顶部', shelf: '搁板', door: '门板',
  blade: '刀片', shade: '灯罩', band: '表带', dial: '表盘', lens: '镜片', fabric: '面料',
  lining: '内衬', surface: '表面', strap: '带子', rim: '边框', wheel: '车轮',
};

function readable(text: string) {
  return text.replace(/[_-]+/g, ' ').replace(/([a-z0-9])([A-Z])/g, '$1 $2')
    .replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2').trim().replace(/\s+/g, ' ');
}

function translated(text: string) {
  const key = readable(text).toLowerCase().replace(/ ([a-z])/g, (_, c: string) => c.toUpperCase());
  if (Object.hasOwn(names, key)) return names[key];
  const match = key.match(/^(.+)(Color|Colour|Material|Finish|Shape|Size|Width|Length|Height|Depth|Style)$/);
  if (match && Object.hasOwn(parts, match[1])) return parts[match[1]] + names[match[2].toLowerCase()];
}

export function attributeLabel(key: string, labels: Record<string, string>, title?: string): string {
  const choices = [labels[key], title, key].filter((value): value is string =>
    typeof value === 'string' && !!value.trim());
  const chinese = choices.find(value => /\p{Script=Han}/u.test(value)) ||
    translated(key) || (title && translated(title));
  const source = [title, labels[key], key].find(value =>
    typeof value === 'string' && /[a-z]/i.test(value) && !/\p{Script=Han}/u.test(value));
  if (!source) return chinese || key;
  const english = readable(source).replace(/\b[a-z]/g, c => c.toUpperCase());
  return chinese ? `${chinese}（${english}）` : english;
}
