# 测试商品核心属性卡（脱敏业务上下文）

> **用途**：供广告投放分析 Agent 区分「**直接精准/词组否定**」还是「**强相关高 ACOS 词降价观察**」的核心商品上下文。  
> **脱敏说明**：所有品牌名、店铺名、Campaign 名称及竞品 ASIN 均已替换为脱敏占位符，可直接用于本地评测与工作区 `evals/`。

---

## 1. ASIN `B09X8899AA`（3C音频主力款）

- **SKU / MSKU**：`CB-EARBUD-PRO-BLK` / `MSKU-AMZ-EARBUD-BLK`
- **所属脱敏品牌**：`SoundWave`
- **关联广告活动**：
  - 美国站（USD）：`CMP-US-SP-EARBUD-AUTO`、`CMP-US-SP-EARBUD-EXACT`（售价 `$54.99`，目标 ACOS `25%`，盈亏平衡 ACOS `38%`）
  - 日本站（JPY）：`CMP-JP-SP-EARBUD-AUTO`（售价 `￥7,980`，目标 ACOS `25%`）
- **核心品名**：ANC 主动降噪真无线蓝牙耳机（曜石黑）
- **关键物理与功能属性**：
  - **形态与连接**：真无线入耳式（True Wireless In-Ear），Bluetooth 5.3，USB-C 快充口
  - **核心卖点**：-42dB 混合主动降噪（ANC）、双麦通话降噪、单次续航 8h / 总续航 32h、IPX5 级防汗防泼溅
  - **颜色与材质**：哑光曜石黑 ABS 磨砂充电仓 + 亲肤液态硅胶耳塞（随盒附 S/M/L 三对）
  - **重量与尺寸**：单耳 4.5g，整盒 185g（10.5 x 8.5 x 4.2 cm）
  - **适用场景**：飞机/高铁/地铁通勤降噪、办公室专注、健身房慢跑防汗
- **明确不兼容 / 必须排除点（高危否词依据）**：
  1. **非有线耳机**：无 3.5mm 音频接口，不适配纯有线/航空双孔插头场景（`wired headphones`、`3.5mm jack`、`有線イヤホン` 直接否定）。
  2. **非骨传导 / 非游泳耳机**：仅支持 IPX5 防汗淋雨，**不可水下游泳佩戴**（`swimming`、`bone conduction`、`水泳`、`骨伝導` 直接否定）。
  3. **非医疗助听器**：无医疗器械认证（`hearing aid`、`補聴器` 直接否定）。
  4. **非单独替换配件**：不单卖硅胶耳帽或单个充电盒（`replacement ear tips`、`イヤーピース 交換` 直接否定）。
- **自家品牌词清单**：`soundwave`、`soundwave anc earbuds`
- **已知竞品品牌词与竞品 ASIN**：`sony wf 1000xm5`、`bose quietcomfort earbuds`、`airpods pro`、`b08compet01`

---

## 2. ASIN `B09K7755BB`（电脑外设主力款）

- **SKU / MSKU**：`CB-KB-MECH-75` / `MSKU-AMZ-MECHKB-WHT`
- **所属脱敏品牌**：`GeekKey`
- **关联广告活动**：
  - 美国站（USD）：`CMP-US-SP-MECHKB-BROAD`（售价 `$89.99`，目标 ACOS `28%`，盈亏平衡 ACOS `42%`）
- **核心品名**：75% 配列三模热插拔机械键盘（RGB 冰川白）
- **关键物理与功能属性**：
  - **配列与结构**：84 键 75% 紧凑配列、Gasket 软弹结构、全键支持 3/5 脚轴体热插拔（Hot-Swappable）
  - **连接模式**：三模连接（2.4G 无线接收器 + Bluetooth 5.1 + USB-C 有线）
  - **兼容系统**：原生支持 Windows / macOS 双系统键帽与一键切换开关
  - **材质与尺寸**：PBT 双色注塑键帽、RGB 贴片背光、重量 920g（34.0 x 15.5 x 5.0 cm）
  - **适用场景**：桌面办公码字、客制化玩家、PC/Mac 桌搭游戏
- **明确不兼容 / 必须排除点（高危否词依据）**：
  1. **非平板保护壳键盘**：不是 iPad / 平板专用磁吸皮套键盘（`ipad keyboard case`、`tablet cover` 直接否定）。
  2. **非笔记本内置维修键盘**：非 Dell/HP/ThinkPad 笔记本机身替换内胆键盘（`replacement keyboard`、`laptop repair` 直接否定）。
  3. **非廉价静音薄膜键盘**：线性/段落机械轴有机械敲击声，且定价 `$89.99`（`cheap membrane keyboard`、`silent office $15` 直接否定）。
- **自家品牌词清单**：`geekkey`、`geekkey 75 keyboard`
- **已知竞品品牌词与竞品 ASIN**：`keychron k2 pro`、`nuphy air75`、`logitech mx mechanical`、`b08compet02`

---

## 3. ASIN `B09P4433CC`（德国站宠物智能家居款）

- **SKU / MSKU**：`CB-PET-FEEDER-WIFI` / `MSKU-EU-PETFEEDER-4L`
- **所属脱敏品牌**：`SmartPaw`
- **关联广告活动**：
  - 德国站（EUR）：`CMP-DE-SP-PETFEEDER-MAN`（售价 `€79.99`，目标 ACOS `22%`，盈亏平衡 ACOS `36%`）
- **核心品名**：4L 智能 APP 远程可视自动宠物喂食器（欧洲版 CE 认证）
- **关键物理与功能属性**：
  - **容量与材质**：4L 储粮桶（约装 1.8kg 干粮），食品级 304 不锈钢食盆 + ABS 机身
  - **智能功能**：2.4GHz WiFi 手机 APP 定时定量喂食、1080P 高清广角夜视摄像头 + 双向语音、断电备用干电池双供电
  - **尺寸与重量**：22.0 x 22.0 x 35.0 cm，重 1,650g，欧标 220V-240V 插头
  - **适用对象**：猫咪与小型犬（适用 3~12mm 冻干/膨化干粮）
- **明确不兼容 / 必须排除点（高危否词依据）**：
  1. **非消耗品猫粮/狗粮**：不售卖宠物食品本身（`hundefutter`、`trockenfutter`、`nassfutter`、`katzenfutter` 直接否定）。
  2. **非自动猫砂盆 / 宠物饮水机**：属于干粮喂食器，不含喝水泵或铲屎功能（`katzenklo`、`trinkbrunnen` 直接否定）。
  3. **不支持湿粮罐头 & 不适合超大型犬 10L+ 巨型桶**：`nassfutter` 直接否定；`xxl 10l` 高花费不转化可降价或观察排除。
- **自家品牌词清单**：`smartpaw`、`smartpaw futterautomat 4l`
- **已知竞品品牌词与竞品 ASIN**：`petlibro`、`honeyguaridan`
