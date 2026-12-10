/*blov18_helper*/
// r59（视觉 A-F + 情绪 result 槽）：A 气泡尾巴偏侧 0.25/0.75 镜像；B 胶囊小尾巴 CA 3.57fps 1.6pt 摆动；
// C 胶囊跑马灯默认关（BL_PILL_MARQUEE_ON=1 回滚）；D 注意力框外侧 9-slice 光晕正弦呼吸 0.62↔0.85 / 2.0s（相对变化 27.1%）；
// 接口契约 stt.result{kind,face,text,ts,hold_ms} 未过期期间优先覆盖颜文字/状态文字，过期回落 rotateFace（fail-open）。
// round18 批次2 + round19 观感重做：常驻「操作态 + 注意力」叠加层（JXA / osascript -l JavaScript）。
// 由 overlay_daemon.py spawn；轮询 <DIR>/state.json 决定显隐，每 500ms 写 <DIR>/ack.json 心跳。
// round19 变更（观感/文案，架构不动）：
//   1) pill 主行 「她正在操作 · <App>」；第二行显示 daemon 派生的状态颜文字（faces 列表，本地 2.6s 轮换）；
//   2) HUD：渐变双描边 + 四角刻线 + 顶部微光扫过（CA 驱动）；每屏边框加四角刻线；
//   3) 注意力框：2px(物理)细描边 + 更大圆角 + 3 层柔和外发光 + 轻微呼吸 + 强 ease-out(spring 感) 位置/尺寸插值；
//   4) ack.wins 语义 = 可见窗口数：结束即 close 窗口对象，结束后 wins=0。
// 所有动画仍由 Core Animation 系统驱动（JS 主循环只做状态变化），稳态零逐帧改层。
// 只创建 NSWindow：不读屏、不注入事件、不夺焦、点击穿透、sharingType=0（从 screencapture 排除）。
ObjC.import('Cocoa');
ObjC.import('QuartzCore');

function envStr(key, def) {
  try {
    var v = $.NSProcessInfo.processInfo.environment.objectForKey(key);
    if (v) {
      var s = ObjC.unwrap(v);
      if (s !== null && s !== undefined) return String(s);
    }
  } catch (e) {}
  return def;
}
var DIR = envStr('BL_OVERLAY_DIR', '/tmp/bl_overlay');
var STATE_PATH = DIR + '/state.json';
var ACK_PATH = DIR + '/ack.json';
var SHARE_FORCE = envStr('BL_OVERLAY_SHARE', '') === '1';  // 仅 drill 证明「画出来了」用
var PID = Number($.NSProcessInfo.processInfo.processIdentifier);
var T_START = Date.now();
// r71 加固（真机「操作结束后提示框残留」根因修复）：
//   ① 看门狗：daemon/写入方进程死亡后 state.json 不再更新 ⇒ 超过 45s 未更新就自杀退出，
//      绝不留下被 launchd 收养的孤儿窗口；
//   ② 有界寿命：连续 active 超过 cfg.maxSec（daemon 写入 state.max_sec，600s）自动淡出退出。
// 检查频率 15s（低频，避开 1.6s 眨眼/呼吸动画节奏，稳态零额外 CPU）。
var WATCHDOG_STALE_MS = 45000;
var WATCHDOG_CHECK_MS = 15000;

function readText(path) {
  try {
    var d = $.NSData.dataWithContentsOfFile(path);
    if (!d) return null;
    var s = $.NSString.alloc.initWithDataEncoding(d, $.NSUTF8StringEncoding);
    if (!s) return null;
    return ObjC.unwrap(s);
  } catch (e) { return null; }
}
function writeText(path, txt) {
  try {
    var data = $(txt).dataUsingEncoding($.NSUTF8StringEncoding);
    $.NSFileManager.defaultManager.createFileAtPathContentsAttributes(path, data, $());
  } catch (e) {}
}
function stateMtimeMs() {
  // ① 看门狗用的 state.json mtime（ms）；文件不存在/读不到返回 0（按「写入方已死」处理）。
  try {
    var attrs = $.NSFileManager.defaultManager.attributesOfItemAtPathError(STATE_PATH, null);
    if (!attrs) return 0;
    var d = attrs.objectForKey($.NSFileModificationDate);
    if (!d) return 0;
    return Number(d.timeIntervalSince1970) * 1000;
  } catch (e) { return 0; }
}
function col(r, g, b, a) {
  return $.NSColor.colorWithCalibratedRedGreenBlueAlpha(r, g, b, a);
}
var PALETTES = {
  // r34：DeepSeek 品牌蓝（源 DSH design-platform.css：--dsw-static-deepseek-450/500/400）
  // 450 #5686FE 主描边 / 500 #4176E6 深档 / 400 #7AAAFF 亮档（发光/刻线/内环）
  deepseek: {border: [0.3373, 0.5255, 0.9961], dot: [0.4784, 0.6667, 1.0],
             accent: [0.4784, 0.6667, 1.0], deep: [0.2549, 0.4627, 0.9020],
             bg: [0.035, 0.049, 0.078, 0.90], face: [0.85, 0.90, 1.0]},
  cyan: {border: [0.47, 0.86, 1.0], dot: [0.47, 0.86, 1.0], bg: [0.04, 0.06, 0.09, 0.90],
         accent: [0.72, 0.96, 1.0], face: [0.70, 0.90, 1.0]},
  amber: {border: [1.0, 0.78, 0.36], dot: [1.0, 0.82, 0.42], bg: [0.09, 0.07, 0.04, 0.90],
          accent: [1.0, 0.90, 0.62], face: [1.0, 0.88, 0.66]},
  mono: {border: [0.82, 0.86, 0.90], dot: [0.86, 0.90, 0.94], bg: [0.07, 0.08, 0.09, 0.90],
         accent: [0.94, 0.96, 0.99], face: [0.84, 0.88, 0.93]}
};
function pal(name) {
  if (PALETTES[name]) return PALETTES[name];
  return PALETTES.deepseek;   // r34：默认 = DeepSeek 蓝（未知/旧主题名安全兜底）
}

function rgbaHex(c) {
  try {
    var h = '#';
    for (var i = 0; i < 3; i++) {
      var v = Math.round(Math.max(0, Math.min(1, Number(c[i]))) * 255).toString(16).toUpperCase();
      h += (v.length < 2) ? ('0' + v) : v;
    }
    return h;
  } catch (e) { return ''; }
}
function cgColor(c, a) {
  return col(c[0], c[1], c[2], a).CGColor;
}
// 中文字体：优先 PingFang SC，缺字回退系统 UI 字体（保证颜文字/中文都不是豆腐块）
function uiFont(size, bold) {
  try { var f = $.NSFont.fontWithNameSize('PingFang SC', size); if (f) return f; } catch (e) {}
  try { return bold ? $.NSFont.boldSystemFontOfSize(size) : $.NSFont.systemFontOfSize(size); } catch (e) {}
  return null;
}
function textWidth(txt, size) {
  var measured = 0;
  try {
    var font = $.NSFont.systemFontOfSize(size);
    var attrs = $.NSDictionary.dictionaryWithObjectForKey(font, $.NSFontAttributeName);
    var sz = $(String(txt)).sizeWithAttributes(attrs);
    measured = Number(sz.width) || 0;
  } catch (e) { measured = 0; }
  // 逐字符估算（东亚宽字符/颜文字符号按 1em、ASCII 按 0.6em），取两者较大值：
  // 保证中英文/颜文字混排时不会因为系统测量偏差把第二行裁在胶囊边缘
  var est = 0;
  var str = String(txt || '');
  for (var i = 0; i < str.length; i++) {
    var c = str.charCodeAt(i);
    est += (c >= 0x2000) ? size : size * 0.60;
  }
  return Math.ceil(Math.max(measured, est));
}
// 主屏 backing scale（物理像素/逻辑点）：用于把「2px 视觉宽度」换算成点宽（1x 屏=2.0pt，2x 屏=1.0pt）
function mainScale() {
  try {
    if (screens.length) {
      var v = screens[0].scale;
      if (v && v > 0) return Number(v);
    }
    var sc = $.NSScreen.mainScreen;
    if (sc) return Number(sc.backingScaleFactor) || 1.0;
  } catch (e) {}
  return 1.0;
}
// NSScreen.frame 是 Cocoa 坐标（左下原点）；这里一并给出 visibleFrame 供 pill 定位
function screenList() {
  var out = [];
  try {
    var ss = $.NSScreen.screens;
    for (var i = 0; i < ss.count; i++) {
      var sc = ss.objectAtIndex(i);
      var f = sc.frame;
      var v = sc.visibleFrame;
      out.push({
        x: Number(f.origin.x), y: Number(f.origin.y),
        w: Number(f.size.width), h: Number(f.size.height),
        vx: Number(v.origin.x), vy: Number(v.origin.y),
        vw: Number(v.size.width), vh: Number(v.size.height),
        scale: Number(sc.backingScaleFactor) || 1.0
      });
    }
  } catch (e) {}
  return out;
}
function mkWindow(x, y, w, h) {
  var win = $.NSWindow.alloc.initWithContentRectStyleMaskBackingDefer(
    $.NSMakeRect(x, y, w, h), 0, 2, false);
  win.setOpaque(false);
  win.setBackgroundColor($.NSColor.clearColor);
  win.setLevel(1000);
  win.setIgnoresMouseEvents(true);
  win.setHasShadow(false);
  win.setCollectionBehavior(1 | 16 | 256);  // canJoinAllSpaces|stationary|fullScreenAuxiliary
  try { win.setHidesOnDeactivate(false); } catch (e) {}
  try { win.setCanHide(false); } catch (e) {}
  try { win.setReleasedWhenClosed(false); } catch (e) {}
  try { win.setSharingType(SHARE_FORCE ? 1 : 0); } catch (e) {}  // 0 = NSWindowSharingNone
  return win;
}
function mkLayerView(fr) {
  var v = $.NSView.alloc.initWithFrame(fr);
  v.setWantsLayer(true);
  return v;
}
function frontAppName() {
  try {
    var wa = $.NSWorkspace.sharedWorkspace.frontmostApplication;
    if (!wa) return '';
    var n = wa.localizedName;
    if (!n) return '';
    return String(ObjC.unwrap(n) || '');
  } catch (e) { return ''; }
}

// ---------------------------------------------------------------- Core Animation 工具
// 一次性把动画挂到 layer 上，之后由 render server 自己跑（JS 零逐帧成本）。
// 注意：JXA 的 QuartzCore 桥只暴露部分类方法 —— CABasicAnimation.animationWithKeyPath 与
// layer.addAnimationForKey 可用；CAShapeLayer/CATransaction/NSAnimationContext 不可用，故不依赖它们。
function caAnim(keyPath, from, to, dur, autoRev, timing) {
  var a = $.CABasicAnimation.animationWithKeyPath(keyPath);
  try { if (from !== null && from !== undefined) a.setFromValue(from); } catch (e) {}
  try { if (to !== null && to !== undefined) a.setToValue(to); } catch (e) {}
  a.setDuration(dur);
  if (autoRev) a.setAutoreverses(true);
  a.setRepeatCount(1e9);
  a.setRemovedOnCompletion(false);
  try {
    a.setTimingFunction($.CAMediaTimingFunction.functionWithName(timing || 'easeInEaseOut'));
  } catch (e) {}
  return a;
}
// spring 感 ease-out：控制点 (0.16,1.0)(0.3,1.0) —— 前段快、末段极缓，比纯 linear 自然
function easeOutSpring(tf) {
  try {
    var a = $.CAMediaTimingFunction.functionWithControlPoints(0.16, 1.0, 0.3, 1.0);
    if (a) return a;
  } catch (e) {}
  try { return $.CAMediaTimingFunction.functionWithName('easeOut'); } catch (e) {}
  return null;
}
function addBreath(layer, lo, hi, dur) {
  try { layer.addAnimationForKey(caAnim('opacity', lo, hi, dur, true), 'bl_breath'); } catch (e) {}
}
function addPulse(layer, lo, hi, dur) {
  try { layer.addAnimationForKey(caAnim('opacity', lo, hi, dur, true), 'bl_pulse'); } catch (e) {}
}
// r59-D：正弦呼吸 —— CAKeyframeAnimation 采样一个完整正弦周期（0→2π：lo→hi→lo）。
// 比 autoreverse 三角波更接近「呼吸」，且仍由 render server 逐帧插值（JS 零逐帧成本）。
// 返回实际使用的采样数组供 ack/证据自证；失败 fail-open 回退旧三角波 addBreath。
function addSineBreath(layer, lo, hi, dur, name) {
  try {
    var vals = [], n = 9;
    for (var i = 0; i < n; i++) {
      var ph = i / (n - 1) * 2 * Math.PI;
      vals.push(Number((lo + (hi - lo) * 0.5 * (1 - Math.cos(ph))).toFixed(5)));
    }
    var a = $.CAKeyframeAnimation.animationWithKeyPath('opacity');
    a.setValues(vals);
    a.setDuration(dur);
    a.setRepeatCount(1e9);
    a.setRemovedOnCompletion(false);
    try { a.setTimingFunction($.CAMediaTimingFunction.functionWithName('linear')); } catch (e1) {}
    layer.addAnimationForKey(a, name || 'bl_sine_breath');
    try { layer.setOpacity(Number(((lo + hi) / 2).toFixed(5))); } catch (e2) {}
    return {kind: 'sine', lo: lo, hi: hi, dur: dur, samples: n, values: vals,
            rel_change: Number(((hi - lo) / hi).toFixed(5)), timer: 'core-animation'};
  } catch (e) { return null; }
}
// r34b：真光晕 = CALayer shadow 通道（高斯式 bloom：亮度从轮廓连续衰减，无任何可见硬边层）。
// 呼吸由 CA 直接驱动 shadowRadius / shadowOpacity（二者皆 CALayer 文档化 animatable 属性），
// render server 逐帧插值，JS 零逐帧成本。**不再用 borderWidth 叠圈**（那是同心硬边，被否决）。
// 失败一律 fail-open：模型层先写静态柔和外阴影（仍有光晕、只是不呼吸），不抛异常。
var GLOW_R_MIN = 10, GLOW_R_MAX = 22;                 // 光晕半径 pt：10 -> 22（高斯扩散）
var GLOW_O_MIN = 0.52, GLOW_O_MAX = 1.00;             // r70-D：呼吸光晕更明显（原 0.35->0.85，仍为呼吸、非实心描边）
// r37 光晕介质：单一解析 master 图 + 9-slice（角块 1:1 / 边条沿边拉伸）。
// 一张 master 同时供四角与四边：master18(656px@4x, R=18pt) 供全屏框内侧、master12(608px@4x, R=12pt)
// 供注意力框外侧；切 20 张 2x 资产（16 张 9-slice + 4 张方角回滚角块）。角块在 Retina 上 1:1，
// 边条沿边拉伸、衰减轴 1:1 → 无论框多大半径误差都为 0；角块带圆角内侧 mask（注意力框内部 0 光）。
var GLOW = {mode: '9-slice', shadowAnim: 0, err: ''};
var GLOW_SLICE_MODE = '9-slice';
var GLOW_DEPTH_PT = 32;              // 单向衰减深度(pt)
var GLOW_SIGMA_PT = 5.6;             // 高斯 sigma(pt)
var GLOW_PEAK_A = 0.95;              // r70-D：资产峰值 alpha 上调（原 0.78），光晕更亮但仍高斯连续衰减
var GLOW_CORNER_PX = 100;            // 全屏框角块 2x 像素 = 2*(18+32)
var GLOW_EDGE_STRIP_PX = [2, 64];    // 边条 2x 像素：沿边 2 / 衰减轴 64
var GLOW_MASTER_18 = {name: 'master18.png', px: 656, r_pt: 18, hash: '16148d07913d283d'};
var GLOW_MASTER_12 = {name: 'master12.png', px: 608, r_pt: 12, hash: 'bff27fc39853e780'};
var GLOW_ASSET_HASH = '811a71a408d0d497';
// r76（用户：呼吸效果太弱）：峰值不动（=1.00，不整体提亮），只把低谷压低、周期缩短，让 alpha 摆幅变大。
var FRAME_GLOW_O_MIN = 0.55, FRAME_GLOW_O_MAX = 1.00;   // r76：0.80/1.00→0.55/1.00（相对摆幅 20%→45%，均值 0.90→0.775）
var FRAME_GLOW_DEPTH_PT = GLOW_DEPTH_PT;
var FRAME_GLOW_SIGMA_PT = GLOW_SIGMA_PT;
// r74（用户：操作提示层的反光区域要更大更显眼）：主光晕之外再叠一层「同一 9-slice 介质按 S 倍拉伸」的柔光。
// 不新增烘焙资产；拉伸同时放大 sigma（5.6→~8.7pt），可见扩散半径 ~20pt→~50pt。
// r76：柔光层也改为大摆幅呼吸（均值与 r75 持平，只拉大振幅）——它在低谷几乎消失、峰值向屏内铺开，
// 肉眼看到的是「光晕在向外呼/向内收」，而不是整体变亮。
var FRAME_GLOW_HALO_SCALE = 1.55;
var FRAME_GLOW_HALO_O_MIN = 0.10, FRAME_GLOW_HALO_O_MAX = 0.45;   // r76：0.20/0.36→0.10/0.45（均值 0.28→0.275 不变，摆幅 0.16→0.35）
// r76：第三层「超柔光」——在两层之外再加一层更宽、更淡的高斯尾（32pt×1.85≈59pt 扩散）。
// 只在最外围加宽，不加任何贴着框线的细线层（用户 8560e2b 已否决过细线）。
var FRAME_GLOW_ULTRA_SCALE = 1.85;
var FRAME_GLOW_ULTRA_O_MIN = 0.04, FRAME_GLOW_ULTRA_O_MAX = 0.24;   // 均值 0.14，峰值仅为主光晕的 ~1/4，只负责「外扩的呼吸感」
// r76：整框层（框线 + 角标 + 所有光晕的父 layer）呼吸下限：0.66→0.58，周期 2.8s→1.6s，并与光晕同相。
var FRAME_ROOT_O_MIN = 0.58, FRAME_ROOT_O_MAX = 1.00;
// r74：框线/内层细描边的可调常量（原为散落在 buildBorders 里的字面量）
var FRAME_BORDER_PT = 1.8;             // r75：2.5→1.8pt（用户反馈「屏幕一圈多了一条细线」→ 回到单层细框）
var FRAME_BORDER_ALPHA = 0.42;         // r75：0.72→0.42（反馈「不透明度太高」→ 只留柔和泛光，不要实线感）
// r51：胶囊光晕改为「光源=胶囊描边、只向描边外侧扩散」——复用注意力框外侧光晕的同一 9-slice 介质
// （master12，R=12，衰减深度 32pt、峰值 alpha 0.78、CA opacity 呼吸）。窗口四边各外扩 PILL_GLOW_PAD_PT，
// 内容矩形在窗口内偏移 (PG,PG)，屏幕上胶囊可见位置不变；内部 0 光由 9-slice 内侧 mask 结构保证。
var PILL_GLOW_HALO_SCALE = 1.45;       // r76：1.3→1.45（32pt→46.4pt 扩散），柔光更「厚」且随呼吸伸缩更明显
var PILL_GLOW_ULTRA_SCALE = 1.70;      // r76：第三层超柔光（32pt→54.4pt 扩散），只加在最外围
var PILL_GLOW_PAD_PT = Math.ceil(GLOW_DEPTH_PT * Math.max(PILL_GLOW_HALO_SCALE, PILL_GLOW_ULTRA_SCALE));   // r76：按最大扩散半径外扩窗口（42→55pt）
var PILL_GLOW_O_MIN = 0.50, PILL_GLOW_O_MAX = 1.00;   // r76：0.72/1.00→0.50/1.00（相对摆幅 28%→50%，均值 0.86→0.75，不整体提亮）
var PILL_GLOW_HALO_O_MIN = 0.08, PILL_GLOW_HALO_O_MAX = 0.46;   // r76：0.20/0.34→0.08/0.46（均值 0.27 不变，摆幅 0.14→0.38）
var PILL_GLOW_ULTRA_O_MIN = 0.03, PILL_GLOW_ULTRA_O_MAX = 0.22;   // 超柔光：均值 0.125，峰值仅为主光晕的 ~1/5

// ---- r35c 圆角框：屏边内缩 + 每角真实半径象限弧光精灵（4x PNG，不运行时非均匀拉伸）
var FRAME_INSET_PT = 0;           // r44：0 = 边框线贴屏幕边缘（原 10pt 会在四周留一圈未覆盖空带）
var FRAME_CORNER_R_PT = 18;       // 全屏框圆角半径 18pt（候选 A=16 / B=22 见证据 PNG）
var FRAME_CORNER_TICK_INSET_PT = FRAME_CORNER_R_PT + 4;   // 四角刻线内移到圆角之外
// ---- r40 注意力框气泡（与胶囊同源颜文字；圆角 + 内侧呼吸柔光 + 160ms 入/出）----

// ---- r44 注意力框气泡改版（用户追加口径：底色/描边/字体/文字颜色与胶囊 buildPill 完全一致）----
// 只保留「漫画气泡 + 尖端尾巴」的形状语言；光晕 sprite 与光晕呼吸全部移除。
// 4x RGBA PNG：填充=palette.bg(alpha=0.90)、描边=palette.border(alpha=0.85)，与胶囊同一套调色（4 主题 × 上下 2 方向）
// r64：斜向尾巴资产（构建期 4x 预渲染，沿用 base64 PNG 路，运行时零新依赖）。
// 每主题 4 张：downL/downR × 25°/45°；根线贴气泡底边（画布顶 1pt 处），尾尖斜向探出成非等腰三角。

// r37 资产：20 张 2x PNG（base64）。顺序 = frame 角 4 / frame 边 4 / marker 角 4 / marker 边 4 /
// markerSq 方角回滚角块 4。角块 100px(=50pt@2x, T=R+D) / 88px(=44pt@2x)，边条 2x64（沿边 2 / 衰减 64）。
// r37 资产：20 张 2x PNG（base64）。顺序 = frame 角 4 / frame 边 4 / marker 角 4 / marker 边 4 /
// markerSq 方角回滚角块 4。角块 100px(=50pt@2x, T=R+D) / 88px(=44pt@2x)，边条 2x64（沿边 2 / 衰减 64）。
var GLOW_ASSETS = {
  frame: {
    c: [
      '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'
    ],
    e: {
      t: 'iVBORw0KGgoAAAANSUhEUgAAAAIAAABACAYAAAAwJqZDAAAAlUlEQVR42t2Puw0CQQxEn1crHQERSIQUAPXQEq1RAQENICHiY7nPrglsgxAd4OhpZvyTw7GeALIoCpARZoCsOACjZeBpigYIJTIlrN7ahYdPTn0MNJCwlMi8w+1j2YqcHObGEOExthu0ygSQu85hSHH8RDVYOpQ7DSCvcbit/PftwpXL1ZXN3mF3Nkh4CarypfzC39cLrZc7jcY69GQAAAAASUVORK5CYII=', b: 'iVBORw0KGgoAAAANSUhEUgAAAAIAAABACAYAAAAwJqZDAAAAkElEQVR42t2PMQ7CQAwExxeHcKFGSHyAgkfCJ+EBlEhQURAJxRS3LlB+gKvR7lprw5+PEWEAJZUl+OnMb8avx6b4/SI47AW3d8v57inloU2vWwEvuga9YJhxAJ8megAvnYBgBeCR4IUBwD8zawA3BFEYMzymtVQ2TbG5gaWFyQJqtte0VJFdoHsMHU8IwtrvX9xmIDHZpW14AAAAAElFTkSuQmCC', l: 'iVBORw0KGgoAAAANSUhEUgAAAEAAAAACCAYAAADo+dq5AAAAgElEQVR42uXHsQkCMQBG4fcH4SysFCwdQOdxH69xNSewcAFBrC+XyyX5LQTBAaz8msfT8VwvMkYUQwGyIGESYgRGzGAR5TAYBoloiBJRjWhIi0AqjUkiI3KrzF3HPAUKM5UVdXzSNtAea7xb0m53vD3g/RUD9Kd3P6Tv/4HAn3sBEes8BEohj78AAAAASUVORK5CYII=', r: 'iVBORw0KGgoAAAANSUhEUgAAAEAAAAACCAYAAADo+dq5AAAAdElEQVR42uXHsQ3CMBgF4Xu/ncSxa4TEAikYEpaEASiRoKIgEvKjQ0xAw9ecTvyCre89HBHAeY+uJ7Ts0OVJbO/oBjFvCB4kBtLUyevKEIkBM9qMOZhenSIoDqpNFZ82qzeZimjAjJkRxVCAUZAx2ULBn3sDxhMfoxMUCWwAAAAASUVORK5CYII='
    }
  },
  marker: {
    c: [
      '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'
    ],
    e: {
      t: 'iVBORw0KGgoAAAANSUhEUgAAAAIAAABACAYAAAAwJqZDAAAAkElEQVR42t2PMQ7CQAwExxeHcKFGSHyAgkfCJ+EBlEhQURAJxRS3LlB+gKvR7lprw5+PEWEAJZUl+OnMb8avx6b4/SI47AW3d8v57inloU2vWwEvuga9YJhxAJ8megAvnYBgBeCR4IUBwD8zawA3BFEYMzymtVQ2TbG5gaWFyQJqtte0VJFdoHsMHU8IwtrvX9xmIDHZpW14AAAAAElFTkSuQmCC', b: 'iVBORw0KGgoAAAANSUhEUgAAAAIAAABACAYAAAAwJqZDAAAAlUlEQVR42t2Puw0CQQxEn1crHQERSIQUAPXQEq1RAQENICHiY7nPrglsgxAd4OhpZvyTw7GeALIoCpARZoCsOACjZeBpigYIJTIlrN7ahYdPTn0MNJCwlMi8w+1j2YqcHObGEOExthu0ygSQu85hSHH8RDVYOpQ7DSCvcbit/PftwpXL1ZXN3mF3Nkh4CarypfzC39cLrZc7jcY69GQAAAAASUVORK5CYII=', l: 'iVBORw0KGgoAAAANSUhEUgAAAEAAAAACCAYAAADo+dq5AAAAdElEQVR42uXHsQ3CMBgF4Xu/ncSxa4TEAikYEpaEASiRoKIgEvKjQ0xAw9ecTvyCre89HBHAeY+uJ7Ts0OVJbO/oBjFvCB4kBtLUyevKEIkBM9qMOZhenSIoDqpNFZ82qzeZimjAjJkRxVCAUZAx2ULBn3sDxhMfoxMUCWwAAAAASUVORK5CYII=', r: 'iVBORw0KGgoAAAANSUhEUgAAAEAAAAACCAYAAADo+dq5AAAAgElEQVR42uXHsQkCMQBG4fcH4SysFCwdQOdxH69xNSewcAFBrC+XyyX5LQTBAaz8msfT8VwvMkYUQwGyIGESYgRGzGAR5TAYBoloiBJRjWhIi0AqjUkiI3KrzF3HPAUKM5UVdXzSNtAea7xb0m53vD3g/RUD9Kd3P6Tv/4HAn3sBEes8BEohj78AAAAASUVORK5CYII='
    }
  },
};
// 位置插值（spring ease-out）：改 view frame 后给 backing layer 挂位置动画，模型值仍是终点
try {
  var NSValuePointFn = $.NSValue.valueWithPoint ? 'valueWithPoint' : '';
} catch (e) { var NSValuePointFn = ''; }
function npv(x, y) {
  try {
    if (NSValuePointFn) return $.NSValue.valueWithPoint($.NSMakePoint(x, y));
  } catch (e) {}
  return null;
}
try {
  var NSValueRectFn = $.NSValue.valueWithRect ? 'valueWithRect' : '';
} catch (e) { var NSValueRectFn = ''; }
function nrv(r) {
  try {
    if (NSValueRectFn) return $.NSValue.valueWithRect(r);
  } catch (e) {}
  return null;
}
function animateMove(view, fromCx, fromCy, toCx, toCy, dur) {
  if (!view || !view.layer) return;
  // r64-B3：同 key 动画在跑则不重挂（模型值已是终点，跳过只少抖；animationForKey 不可用时退化为不去重，不抛错）
  try { if (view.layer.animationForKey && view.layer.animationForKey('bl_move')) return; } catch (e0) {}
  try {
    var fromV = npv(fromCx, fromCy), toV = npv(toCx, toCy);
    if (!fromV || !toV) return;
    var a = $.CABasicAnimation.animationWithKeyPath('position');
    a.setFromValue(fromV); a.setToValue(toV); a.setDuration(dur);
    var tf = easeOutSpring();
    if (tf) a.setTimingFunction(tf);
    a.setRemovedOnCompletion(true);
    view.layer.addAnimationForKey(a, 'bl_move');
  } catch (e) {}
}
// 尺寸插值（与位置同步）：bounds 动画 + position 动画，让矩形在移动的同时平滑变形
function animateResize(view, oldW, oldH, newW, newH) {
  if (!view || !view.layer) return;
  try {
    var fromR = nrv($.NSMakeRect(0, 0, oldW, oldH));
    var toR = nrv($.NSMakeRect(0, 0, newW, newH));
    if (!fromR || !toR) return;
    var a = $.CABasicAnimation.animationWithKeyPath('bounds');
    a.setFromValue(fromR); a.setToValue(toR); a.setDuration(0.22);
    var tf = easeOutSpring();
    if (tf) a.setTimingFunction(tf);
    a.setRemovedOnCompletion(true);
    view.layer.addAnimationForKey(a, 'bl_resize');
  } catch (e) {}
}
// 微光扫过：一条竖直柔光带在 pill 内横向匀速扫过（CA 驱动，repeat 无限）
function addSweep(layer, w, h, dur) {
  try {
    var a = $.CABasicAnimation.animationWithKeyPath('position');
    a.setFromValue(npv(-40, h / 2));
    a.setToValue(npv(w + 40, h / 2));
    a.setDuration(dur);
    a.setRepeatCount(1e9);
    a.setRemovedOnCompletion(false);
    a.setTimingFunction($.CAMediaTimingFunction.functionWithName('linear'));
    layer.addAnimationForKey(a, 'bl_sweep');
  } catch (e) {}
}

// r70：鲸鱼动画 = DSH chat 真实资产 running-whale@2x.png（APNG 28x28 / 60 帧 / 50ms / 3.0s，真鲸鱼游动帧）
// 由离线脚本逐帧合成/重着色（alpha 遮罩 + DSH 深色纵向渐变 #8ABCFE→#7D9ADE）后内嵌为帧序列；
// 按 10fps 采样（每 2 帧取 1 帧，30 tick x 100ms = 原 3.0s 周期）。**不再**使用整体 scale/透明脉冲冒充游动。
// ===== r70-B：统一文字扫光（shimmer，105deg 斜带 / 1.5s 周期 / steps(48) / 全局共享相位）=====
// 方案：base 文字用 SHIMMER_TEXT（比光带暗 ≥0.12 relLum）；在其上叠一份同文本、光带色的 twin（作为 base 的子视图，
// 随父自动移动/改宽/继承 alpha），twin 的 layer 挂离屏位图遮罩（105deg 斜带，核心 20%W、两侧 40%W 羽化；
// 实测自绘图片的 CGImage 为 null，遮罩内容必须取 NSBitmapImageRep.CGImage），只对 mask 的 position.x 做 48 级离散位移。
// 所有 twin 共用同一个绝对 beginTime（SHIMMER_BEGIN），相位天然一致，不需要逐帧 tick。
var SHIMMER_ON = envStr('BL_SHIMMER_OFF', '') !== '1';
// r73 颜色（用户 2026-11-24：「字体颜色和流光颜色要和 dsh 那行有鲸鱼尾巴的字颜色一致」）：
// 深色 token 取自 dsh-client-ui-theme/src/styles/design-platform.css:403/404（body[data-ds-dark-theme]）；
// 消费点 dsh-client-ui-chat/src/client/chat/RunningStatus.tsx:42-45（该行文字）+ RunningWhaleTail.tsx:4,14-16（鲸鱼，SVG stroke=currentColor）。
var SHIMMER_BAND = [0.541176, 0.737255, 0.996078];  // #8ABCFE = rgb(138,188,254)：光带色 = --dsw-alias-label-deep-diving-shimmer（dark；relLum 0.4853）
var SHIMMER_TEXT = [0.490196, 0.603922, 0.870588]; // #7D9ADE = rgb(125,154,222)：文字基色 = --dsw-alias-label-deep-diving（dark；relLum 0.3275；与光带差 0.158 ≥0.12 不变）
// r73（用户 2026-11-24 报「闪到最右卡一下再从头」）：r70-B 按 DSH 原版把 48 步挤在周期 66.67% 内，
// 余下 33.33%（0.5s）停在右界——且停的位置带中心 0.9708W 仍有亮带露在文字右缘 → 肉眼=卡住。
// 现改为**连续无缝循环**：位移覆盖整个 1.5s 周期、行程度 = 2×文字宽（亮带左右各恰好出界半个带宽），
// 周期边界处「刚好全出右」与「刚好全进左」是等价位置（回卷落在一步之内且两侧同为外缘微光 → 不可见），
// 任何时刻位移都在推进；96 级离散 = 单步 15.625ms < 60Hz 一帧(16.67ms)，显示帧永不重复位置。
var SHIMMER_CYCLE_SEC = 1.5;               // 周期不变（DSH 1.5s）
var SHIMMER_SWEEP_FRAC = 1.0;              // 位移覆盖整个周期（原 0.6667 = 余 0.5s 空转，即卡顿根因）
var SHIMMER_DELAY_SEC = 0.3;               // 首次起始 delay .3s
var SHIMMER_STEPS = 96;                    // 96 级离散：单步 15.625ms < 16.67ms(60Hz 一帧)
var SHIMMER_TRAVEL_W = 2.0;                // 每周期位移 = 2W = 文字宽 W + 带宽 W（一次「全出右 + 全进左」）
var SHIMMER_P0_W = -0.5;                   // 周期起点 position.x = -0.5W（带右缘恰在文字左缘）
var SHIMMER_BEGIN = 0;
var SHIMMER_MAP = [];
function shimmerNow() { try { return Number($.CACurrentMediaTime()); } catch (e) { return 0; } }
function shimmerBeginTime() {
  if (!SHIMMER_BEGIN) SHIMMER_BEGIN = shimmerNow() + SHIMMER_DELAY_SEC;
  return SHIMMER_BEGIN;
}
function shimmerSet(tf, s) {
  try { tf.setStringValue(s); } catch (e0) {}
  for (var i = 0; i < SHIMMER_MAP.length; i++) {
    if (SHIMMER_MAP[i].b === tf) {
      try { SHIMMER_MAP[i].t.setStringValue(s); } catch (e1) {}
      try { shimmerApply(SHIMMER_MAP[i]); } catch (e2) {}
    }
  }
}
var SHIMMER_MASK_SCALE = 2;
function shimmerMaskImage(W, H) {
  // 离屏 NSImage 遮罩：105deg 斜带（竖直右倾 15 度），核心 20%W、两侧各 40%W 羽化；其余区域全透明。
  // 实测：CALayer.mask.contents 传 CGImage 会得到全透明遮罩（twin 整行消失），必须传 NSImage。
  // 画布 3W 宽、带中心在画布中心 1.5W（r73）：position.x = -0.5W..1.5W 时带中心 = position.x-1.5W+1.5W = position.x，
  // 恰好从 -0.5W（全出左）走到 1.5W（全出右）；带旋转后的斜角外扩也完全落在画布内，不会被裁边。
  try {
    var img = $.NSImage.alloc.initWithSize($.NSMakeSize(3 * W, H));
    if (!img) return null;
    img.lockFocus;
    try {
      $.NSColor.clearColor.setFill;
      $.NSBezierPath.fillRect($.NSMakeRect(0, 0, 3 * W, H));
      var cx = 1.5 * W;
      var rot = $.NSAffineTransform.transform;
      rot.translateXByYBy(cx, H / 2);
      rot.rotateByDegrees(-15);
      rot.translateXByYBy(-cx, -H / 2);
      rot.concat;
      var gL = $.NSGradient.alloc.initWithStartingColorEndingColor($.NSColor.clearColor, $.NSColor.whiteColor);
      gL.drawInRectAngle($.NSMakeRect(cx - 0.5 * W, 0, 0.4 * W, H), 0);
      $.NSColor.whiteColor.setFill;
      $.NSBezierPath.fillRect($.NSMakeRect(cx - 0.1 * W, 0, 0.2 * W, H));
      var gR = $.NSGradient.alloc.initWithStartingColorEndingColor($.NSColor.whiteColor, $.NSColor.clearColor);
      gR.drawInRectAngle($.NSMakeRect(cx + 0.1 * W, 0, 0.4 * W, H), 0);
    } finally { img.unlockFocus; }
    img.setSize($.NSMakeSize(3 * W, H));
    return img;
  } catch (e) { return null; }
}
function shimmerApply(ent) {
  try {
    var tf = ent.b, tw = ent.t;
    if (!tf || !tw) return;
    var W = 0, H = 0;
    try { W = Number(tf.bounds.size.width) || 0; H = Number(tf.bounds.size.height) || 0; } catch (eB) {}
    if (!(W > 8)) W = 140;
    if (!(H > 8)) H = 16;
    if (ent.g && ent.w === W && ent.h === H) return;   // 尺寸未变：不动动画，避免无谓重建
    var g = ent.g;
    if (!g) {
      g = $.CALayer.layer;   // 纯遮罩容器：contents = NSBitmapImageRep 离屏位图 CGImage
      var lay = tw.layer;
      if (!lay) return;
      lay.setMask(g);
      ent.g = g;
    }
    try { g.setContents(shimmerMaskImage(W, H)); } catch (eM) {}
    g.setFrame($.NSMakeRect(-W, 0, 3 * W, H));   // 随父视图当前宽度重算遮罩几何
    var vals = $.NSMutableArray.alloc.init;
    var kt = $.NSMutableArray.alloc.init;
    for (var k = 0; k < SHIMMER_STEPS; k++) {
      // 半步偏置：周期首/末各为「半步大小的外缘微光」而非整步全暗 → 回卷两侧亮度对称、视觉连续
      vals.addObject($.NSNumber.numberWithDouble(
        (SHIMMER_P0_W + ((k + 0.5) / SHIMMER_STEPS) * SHIMMER_TRAVEL_W) * W));
      kt.addObject($.NSNumber.numberWithDouble((k / SHIMMER_STEPS) * SHIMMER_SWEEP_FRAC));
    }
    vals.addObject($.NSNumber.numberWithDouble((SHIMMER_P0_W + SHIMMER_TRAVEL_W) * W));
    kt.addObject($.NSNumber.numberWithDouble(1.0));
    var anim = $.CAKeyframeAnimation.animationWithKeyPath($('position.x'));
    anim.setValues(vals);
    anim.setKeyTimes(kt);
    anim.setCalculationMode($('discrete'));
    anim.setDuration(SHIMMER_CYCLE_SEC);
    anim.setRepeatCount(1e9);
    anim.setBeginTime(shimmerBeginTime());   // 绝对共享相位：重建后相位连续、不跳相
    anim.setRemovedOnCompletion(false);
    g.addAnimationForKey(anim, $('r70bShimmer'));   // 同 key 覆盖旧动画
    ent.w = W; ent.h = H;
  } catch (e) {}
}
function shimmerLayout(tf) {
  if (!SHIMMER_ON || !tf) return;
  try {
    for (var i = 0; i < SHIMMER_MAP.length; i++) {
      if (SHIMMER_MAP[i].b === tf) { shimmerApply(SHIMMER_MAP[i]); return; }
    }
  } catch (e) {}
}
function shimmerTick() {
  if (!SHIMMER_ON) return;
  for (var i = 0; i < SHIMMER_MAP.length; i++) {
    var ent = SHIMMER_MAP[i];
    try {
      var tf = ent.b, tw = ent.t;
      if (!tf || !tw) continue;
      var ff = tf.frame, wf = tw.frame;
      if (Math.abs(Number(ff.origin.x) - Number(wf.origin.x)) > 0.01 ||
          Math.abs(Number(ff.origin.y) - Number(wf.origin.y)) > 0.01 ||
          Math.abs(Number(ff.size.width) - Number(wf.size.width)) > 0.01 ||
          Math.abs(Number(ff.size.height) - Number(wf.size.height)) > 0.01) {
        tw.setFrame(ff);   // 基色文字挪动/改长改短时跟随（宽度变化随后触发位图重生成）
      }
    } catch (eF) {}
    try { shimmerApply(ent); } catch (e2) {}
  }
}
function shimmerAttach(tf) {
  if (!SHIMMER_ON || !tf) return null;
  try {
    var tw = $.NSTextField.alloc.initWithFrame(tf.frame);   // 兄弟视图：tf 的 frame 即同坐标系
    tw.setStringValue(tf.stringValue);
    tw.setBezeled(false); tw.setDrawsBackground(false);
    tw.setEditable(false); tw.setSelectable(false);
    tw.setTextColor(col(SHIMMER_BAND[0], SHIMMER_BAND[1], SHIMMER_BAND[2], 1.0));
    try { tw.setFont(tf.font); } catch (eF) {}
    try { tw.setAlignment(tf.alignment); } catch (eA) {}
    try { tw.cell().setLineBreakMode(tf.cell().lineBreakMode); } catch (eL) {}
    // 兄弟视图：必须位于基色文字之上（父 NSTextField 的 cell 文字会盖住子视图），坐标与 tf 完全一致
    var host = null;
    try { host = tf.superview; } catch (eH) {}
    if (host) {
      try { host.addSubviewPositionedRelativeTo(tw, 1, tf); } catch (eP) { try { host.addSubview(tw); } catch (eP2) {} }
    } else {
      try { tf.addSubview(tw); } catch (eS0) {}
    }
    tw.setWantsLayer(true);
    var lay0 = tw.layer;
    if (!lay0) return null;
    var ent = {b: tf, t: tw, g: null, w: 0, h: 0, host: host};
    shimmerApply(ent);
    SHIMMER_MAP[SHIMMER_MAP.length] = ent;
    if (SHIMMER_MAP.length > 16) SHIMMER_MAP = SHIMMER_MAP.slice(-16);
    return tw;
  } catch (e) { return null; }
}


function buildWhale(parent, h, opt) {
  opt = opt || {};
  try {
    if (!WHALE_UNIQ_B64S || !WHALE_UNIQ_B64S.length) return null;
    var px = Number(opt.px) || WHALE_PX;
    var x = (opt.x === undefined || opt.x === null) ? WHALE_X : Number(opt.x);
    var y = (opt.y === undefined || opt.y === null) ? WHALE_FRAME_Y : Number(opt.y);
    var d = $.NSData.alloc.initWithBase64EncodedStringOptions(WHALE_UNIQ_B64S[0], 0);
    if (!d) return null;
    var img = $.NSImage.alloc.initWithData(d);
    if (!img) return null;
    try { img.setSize($.NSMakeSize(px, px)); } catch (e) {}
    var iv = $.NSImageView.alloc.initWithFrame($.NSMakeRect(x, y, px, px));
    iv.setImage(img);
    try { iv.setImageScaling(3); } catch (e) {}
    try { iv.setAnimates(false); } catch (e) {}
    try { iv.setAlphaValue(1.0); } catch (e) {}
    iv.setWantsLayer(true);
    parent.addSubview(iv);
    // r70：胶囊与气泡共用同一个全局相位定时器（同一帧序、同一帧号 -> 动画完全一致）
    startWhalePlayback(iv);
    return iv;
  } catch (e) { ackErr = 'whale:' + String(e).slice(0, 40); return null; }
}

var app = $.NSApplication.sharedApplication;
app.setActivationPolicy(1);
var T0 = Date.now();
var screens = screenList();
var borders = [];
var pill = null;
var pillTfVal = '';
var pillFaceVal = '';
var pillFaceEmoji = '';   // r64-B4：胶囊当前显示的颜文字（applyStatus/rotateFace 单点写入，气泡同源读取）
var pillFaces = [];
var pillStatusKey = '';
var pillStatusText = '';
var pillFaceLayout = '';
var pillW = 0, pillH = 0;
var lastScreensSig = '';
var mode = 'off';
var activeSince = 0;     // ② 本轮连续 active 起点（ms）；到 maxSec 自杀退出
var lastWatchdog = 0;    // ① 上次看门狗检查时间（ms）
var targetPresence = 0.0;
var presence = 0.0;
var lastGood = T0;
var lastRead = 0;
var lastAck = -1e9;
var lastFront = 0;
var tVisible = 0;
var seq = -1;
var cfg = {idleSec: 120, maxSec: 1800, theme: 'deepseek', opacity: 0.9, app: ''};
var helperApp = '';
var lastFaceTick = 0;
var lastAlphaPresence = -1.0;
// r34：统一节奏基频（呼吸/扫光/刻线取基频的倍数或半相；注意力呼吸 1.6–2.4s 区间）
var RHYTHM_SEC = 1.6;          // r76：基础呼吸周期 2.0→1.6s（略短一档让呼吸更容易被看见，仍 >1s 不闪）
var PHASE_HALF_SEC = 0.8;      // 半相（= RHYTHM_SEC/2）
var SWEEP_PILL_SEC = 4.0;      // 胶囊巡光 = 2× 基频
var FADE_OUT_MS = 160;         // 隐藏前淡出
var PILL_BORDER_PT = 1.4;      // r75：2.0→1.4pt（原 1.0，用户反馈「不透明度太高」折中）
// ---- r68 胶囊视觉收敛（用户 2026-11-24 三条报障的 A/B）----
//    两者独立，勿混。胶囊只保留「呼吸光晕 + 文字」。
var PILL_TAIL_ON = false;      // r68-A：强制关闭（env 回滚口 BL_PILL_TAIL_OFF 已无意义，保留兼容读取）
var PILL_CORNER_TICKS = 0;     // r68-B：0=胶囊不画四角取景框（1=旧行为，仅取证回滚）
// ---- r59 视觉（用户 6 条要求 + 情绪 result 槽覆盖）----
// r68-A：原 PILL_TAIL_ON = envStr('BL_PILL_TAIL_OFF','') !== '1'（默认开）→ 现恒 false，见上。
var PILL_TAIL_SEC = 0.28;                       // B：3.57fps（验收 3–4fps / 250–330ms）
var PILL_TAIL_AMP_PT = 1.6;                     // B：幅度 1.6pt（验收 <=2pt）
var PILL_MARQUEE_ON = envStr('BL_PILL_MARQUEE_ON', '') === '1';   // C：跑马灯默认关（开关仅回滚/取证）
var r59BreathLast = null;                       // 最近一次呼吸动画参数（ack/证据自证）
var pillResult = null, pillResultActive = 0;    // 情绪 result 槽（未过期时覆盖轮换颜文字）
var PILL_H = 48;               // 胶囊高度（两行排版）
var PILL_LEFT_DOT_X = 12;      // 状态点 x
// r34：鲸鱼 = DSH chat 真实资产 running-whale@2x.png 的首帧（APNG 28×28 / 60 帧 / 50ms / 3.0s）
// JXA 桥不支持多帧 contents 动画 → 真实首帧 + CA 游动（缩放/位移/透明度），见报告降级说明。
// r70：鲸鱼帧序列（真实 APNG 逐帧解包 + 重着色，10fps 采样；见 buildWhale/startWhalePlayback）
var WHALE_FRAMES = 60;
var WHALE_LOOP_SEC = 3.0;
var WHALE_APNG = 'running-whale@2x.png (APNG 28x28 / 60f / 50ms / 3.0s)';
var WHALE_PX = 20;               // 显示尺寸(pt)：源线稿内容约占画布 24/28 → 内容高 ~17pt ≈ 1.37× 首行字高
var WHALE_X = 20;                // 固定 x(不随文案截断移动)：状态点右缘 17 → 内容左缘 ~22.1，留 5pt
var WHALE_GAP = 5;
var WHALE_ALIGN_CY = 32.5;       // 首行文字墨迹视觉中心(cocoa pt)：离屏实测 png y 10..21 → 48-15.5
var WHALE_CONTENT_CY = 15 / 28;  // 源图内容中心(自底起)：alpha bbox y 1..25 / 28px 画布
var WHALE_FRAME_Y = WHALE_ALIGN_CY - WHALE_PX * WHALE_CONTENT_CY;   // ≈ 21.79
var WHALE_TEXT_X = WHALE_X + WHALE_PX + WHALE_GAP;                  // = 45
var WHALE_TEXT_X_FALLBACK = 27;
var WHALE_COLOR_LIGHT = '#8ABCFE';
var WHALE_COLOR_DEEP = '#7D9ADE';
var WHALE_TINT_MODE = 'alpha-mask-vertical-gradient';
var WHALE_ASSET_PX = 112;        // 历史值(仅供 ack 追溯)：r70 起真实资产是 28x28 源的 2x=56x56、24 帧去重
var WHALE_UNIQ_B64S = [
  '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'
];
var WHALE_SEQ = [0,0,0,0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,0,0,0];
var WHALE_UNIQ = 24;

// r70：真实帧回放（全局单定时器，所有鲸鱼视图共用同一帧号 -> 相位一致；退出/销毁即 invalidate）。
var WHALE_TICK_SEC = 0.1;   // 10fps（APNG 20fps 隔帧采样，30 tick = 3.0s/loop）
var whaleTimer = null, whaleViews = [], whaleFramesImgs = [], whaleFrameIdx = 0;
var whalePlayback = 'apng-frames';
function unregisterWhaleView(iv) {
  try { for (var i = whaleViews.length - 1; i >= 0; i--) if (whaleViews[i] === iv) whaleViews.splice(i, 1); } catch (e) {}
}
function stopWhalePlayback() {
  try { if (whaleTimer) whaleTimer.invalidate(); } catch (e) {}
  whaleTimer = null; whaleViews = [];
}
function whaleTick() {
  try { shimmerTick(); } catch (eS) {}
  try {
    if (!whaleFramesImgs.length || !whaleViews.length) return;
    whaleFrameIdx = (whaleFrameIdx + 1) % WHALE_SEQ.length;
    var img = whaleFramesImgs[WHALE_SEQ[whaleFrameIdx]];
    for (var i = 0; i < whaleViews.length; i++) { try { whaleViews[i].setImage(img); } catch (e) {} }
  } catch (e) {}
}
function startWhalePlayback(iv) {
  try {
    if (!WHALE_UNIQ_B64S || !WHALE_UNIQ_B64S.length || !iv) return false;
    if (!whaleFramesImgs.length) {
      var imgs = [];
      for (var i = 0; i < WHALE_UNIQ_B64S.length; i++) {
        var d = $.NSData.alloc.initWithBase64EncodedStringOptions(WHALE_UNIQ_B64S[i], 0);
        if (!d) return false;
        var im = $.NSImage.alloc.initWithData(d);
        if (!im) return false;
        try { im.setSize($.NSMakeSize(WHALE_PX, WHALE_PX)); } catch (e) {}
        imgs.push(im);
      }
      whaleFramesImgs = imgs;
    }
    if (whaleViews.indexOf(iv) < 0) whaleViews.push(iv);
    try { iv.setImage(whaleFramesImgs[WHALE_SEQ[whaleFrameIdx]]); } catch (e) {}
    if (!whaleTimer) {
      whaleTimer = $.NSTimer.scheduledTimerWithTimeIntervalRepeatsBlock(WHALE_TICK_SEC, true, whaleTick);
      if (!whaleTimer) { whaleViews = []; return false; }
    }
    whalePlayback = 'apng-frames';
    return true;
  } catch (e) { ackErr = 'whale_play:' + String(e).slice(0, 40); return false; }
}

var animProps = ['opacity', 'transform.scale', 'borderWidth', 'position', 'bounds',
                 'shadowRadius', 'shadowOpacity'];
var ackErr = '';

// ---------------------------------------------------------------- HUD 通用装饰
// 四角刻线（L 形，2 条细条/角）：parent 内坐标；len=每边长，th=线宽
function addCornerTicks(parent, w, h, len, th, c, alpha, inset) {
  var out = [];
  var offs = [[0, 0], [1, 0], [0, 1], [1, 1]];
  for (var i = 0; i < offs.length; i++) {
    var right = offs[i][0], top = offs[i][1];
    var x0 = right ? (w - inset - len) : inset;
    var y0 = top ? (h - inset - th) : inset;
    var hb = mkLayerView($.NSMakeRect(x0, y0, len, th));     // 横线
    hb.layer.setBackgroundColor(cgColor(c, alpha));
    parent.addSubview(hb);
    var vb = mkLayerView($.NSMakeRect(right ? (w - inset - th) : inset,
                                      top ? (h - inset - len) : inset, th, len));  // 竖线
    vb.layer.setBackgroundColor(cgColor(c, alpha));
    parent.addSubview(vb);
    out.push(hb); out.push(vb);
  }
  return out;
}

// ---------------------------------------------------------------- 注意力 marker（单例，lazy 只建一次）
function unionFrame() {
  if (!screens.length) return {x: 0, y: 0, w: 1440, h: 900};
  var minX = 1e9, minY = 1e9, maxX = -1e9, maxY = -1e9;
  for (var i = 0; i < screens.length; i++) {
    var s = screens[i];
    minX = Math.min(minX, s.x); minY = Math.min(minY, s.y);
    maxX = Math.max(maxX, s.x + s.w); maxY = Math.max(maxY, s.y + s.h);
  }
  return {x: minX, y: minY, w: maxX - minX, h: maxY - minY};
}
// 顶左原点逻辑坐标 → 窗口内 Cocoa 坐标（含主屏翻转基线、并集原点偏移；全部逻辑点，不混像素）
function toCocoa(x, yTop, w, h, u) {
  var main = screens.length ? screens[0] : {y: 0, h: u.h};
  var flipBase = Number(main.y) + Number(main.h);   // 主屏顶边在 Cocoa 全局坐标里的 y
  return {x: x - u.x, y: flipBase - (yTop + h) - u.y, w: w, h: h};
}
// rect 落在哪块屏（用于 ack 诊断：屏幕原点偏移 + backing scale）
function screenOf(rect) {
  try {
    var cx = rect[0] + rect[2] / 2, cy = rect[1] + rect[3] / 2;
    for (var i = 0; i < screens.length; i++) {
      var s = screens[i];
      // 逻辑坐标顶左原点：屏幕 y 范围 = flipBase - (s.y+s.h) .. flipBase - s.y
      var main = screens[0];
      var flipBase = Number(main.y) + Number(main.h);
      var top = flipBase - (s.y + s.h);
      if (cx >= s.x && cx <= s.x + s.w && cy >= top && cy <= top + s.h) {
        return {i: i, x: s.x, y: top, w: s.w, h: s.h, scale: s.scale};
      }
    }
  } catch (e) {}
  return null;
}
// r37：注意力框光晕介质 = master12 9-slice（圆角外侧；见 buildMarkerGlowSlices / placeMarkerGlowSlices）
// r70-A：气泡 = 一条整体轮廓（圆角矩形 + 尾巴共用同一路径：单次 fill + 单次 stroke，无拼接三角形）。
// JXA 无法直接给 CAShapeLayer 塞 CGPath（bridge 会崩），故用 NSBezierPath 离屏渲染成 2x NSImage 贴在气泡容器里。
// 生成「圆角矩形 + 尾巴」单条连续路径；tip = 尾巴尖端（气泡本地坐标，可在矩形外）。

// r44：气泡落位计算（纯函数，便于离屏取证复现四种落位）—— 返回气泡矩形 / 尾巴朝向 / clamp 位
//   above：气泡在框视觉上方，尾巴朝下指向框上沿；below：气泡在框下方，尾巴朝上指向框下沿；
//   inside_top：上下都放不下时贴框内上沿，尾巴朝上指向框上沿；clamp：屏内夹紧后按框中心关系取向。
//   gap = 尾巴长度：尖端正好触到框描边外沿（不留缝、不压住框体本身）。
// r64-B1：斜上方落位 —— 气泡落在框斜上方（框在右半屏→气泡偏左上、尾尖朝右下；左半屏镜像）。
// 尾尖 T 精确锚在框上沿靠角内侧（到框 rect 距离 0），按「基座点 R → T」选 45/25 度斜尾；上方空间不足回退旧路径。
// r64-B2：斜尾贴图（构建期 4x PNG，沿用 base64→NSImage→NSImageView 同一路，fail-open）
// r64-B4：气泡单行文本 = 动尾字符 + ': ' + 颜文字（严格 glyph: kaomoji，无状态长句前缀）。
// 颜文字取胶囊当前实际显示值（pillFaceEmoji 单点写入，applyStatus/rotateFace 同源），超宽只截颜文字尾部。
// r64-B3/B4：250ms 动尾 tick 只刷新单行文字（不 setFrame、不挂动画），避免重排抖动。
// r64-B2：应用斜尾落位（气泡位置 + 单行文字 + 斜尾贴图；旧竖直尾/其余斜尾全部 hidden）
// r44：气泡排版 —— 四种落位 + 尾巴永远指向注意力框；跟随矩形移动 160ms；屏内 clamp 保留
// r28：自检——期望可见但窗口不可见/被清透明 → 重建/重新 orderFront，并计数上报 ack
// rect 合法性：非 4 元组 / NaN / 太小 / 全屏 ⇒ 不显示（绝不乱指、绝不整屏闪）

// r59-F：注意力矩形守卫 —— 越界 / 退化(宽高<=0 或 <8) / 超出屏幕可视区 一律 clamp 到屏幕可视区，
// r59-F：追加一行审计日志（<DIR>/overlay.log；只写本地文件，不打扰真实会话）
// ---------------------------------------------------------------- r37 单一 master + 9-slice 光晕
// 角块 1:1（2x 资产 = 2x 像素），边条沿边拉伸、衰减轴 1:1；8 件拼成一个圆角光晕。
// 全屏框：光晕在内侧，wrap 被 host 的 cornerRadius+masksToBounds 裁掉圆角外缘；
// 注意力框：光晕在外侧，角块自带「圆角内侧透明」mask → 圆角内 0 光。失败一律 fail-open。
function sliceView(b64, parent, fr) {
  try {
    if (!b64) return null;
    var d = $.NSData.alloc.initWithBase64EncodedStringOptions(b64, 0);
    if (!d) return null;
    var img = $.NSImage.alloc.initWithData(d);
    if (!img) return null;
    var iv = $.NSImageView.alloc.initWithFrame($.NSMakeRect(fr[0], fr[1], fr[2], fr[3]));
    iv.setImage(img);
    try { iv.setImageScaling(1); } catch (e) {}   // NSImageScaleAxesIndependently：边条沿边拉伸
    try { iv.setAnimates(false); } catch (e) {}
    iv.setWantsLayer(true);
    parent.addSubview(iv);
    return iv;
  } catch (e) { ackErr = 'glow_slice:' + String(e).slice(0, 40); return null; }
}
// 全屏框：光晕在内侧，光源=框线；8 件 = 4 角块(1:1) + 4 边条(沿边拉伸)。
function buildFrameInnerGlow(parent, w, h, S, Rpt, oMin, oMax) {
  try {
    S = S || 1;
    if (Rpt == null) Rpt = FRAME_CORNER_R_PT;
    var A = GLOW_ASSETS && GLOW_ASSETS.frame;
    if (!A) return null;
    var D = GLOW_DEPTH_PT * S, R = Rpt * S, T = R + D;
    if (w < 2 * T + 8 || h < 2 * T + 8) return null;   // fail-open：框太小，不画光晕
    var wrap = mkLayerView($.NSMakeRect(0, 0, w, h));
    parent.addSubview(wrap);
    var c = A.c, e = A.e;
    var parts = [
      sliceView(c[0], wrap, [0, h - T, T, T]),           // TL 角块
      sliceView(c[1], wrap, [w - T, h - T, T, T]),       // TR
      sliceView(c[2], wrap, [0, 0, T, T]),               // BL
      sliceView(c[3], wrap, [w - T, 0, T, T]),           // BR
      sliceView(e.t, wrap, [T, h - D, w - 2 * T, D]),    // 上边条
      sliceView(e.b, wrap, [T, 0, w - 2 * T, D]),        // 下
      sliceView(e.l, wrap, [0, T, D, h - 2 * T]),        // 左
      sliceView(e.r, wrap, [w - D, T, D, h - 2 * T])     // 右
    ];
    for (var i = 0; i < parts.length; i++) {
      if (!parts[i]) { try { wrap.removeFromSuperview(); } catch (e2) {} return null; }
    }
    var bLo = (oMin === null || oMin === undefined) ? FRAME_GLOW_O_MIN : Number(oMin);
    var bHi = (oMax === null || oMax === undefined) ? FRAME_GLOW_O_MAX : Number(oMax);
    // r76：全屏框光晕改用正弦呼吸（一整周期 = RHYTHM_SEC）。原三角波 dur=RHYTHM_SEC 经 autoreverse
    // 实际一周期是 2×RHYTHM_SEC（4.0s），是「呼吸太弱」的主因之一：周期减半 + 正弦更平滑。
    var br = addSineBreath(wrap.layer, bLo, bHi, RHYTHM_SEC, 'bl_frame_sine');
    if (!br) addBreath(wrap.layer, bLo, bHi, RHYTHM_SEC / 2);   // fail-open：回退三角波，dur 按半周期保持同一节奏
    return {wrap: wrap, parts: parts, mode: GLOW_SLICE_MODE, depth_pt: D, breath_lo: bLo, breath_hi: bHi,
            breath_kind: br ? 'sine' : 'triangle', breath_sec: RHYTHM_SEC, scale: S, side: 'inner',
            source: 'border', corner_px: GLOW_CORNER_PX, corner_r_pt: Rpt, slices: 8};
  } catch (e) { ackErr = 'frame_glow:' + String(e).slice(0, 40); return null; }
}
// 注意力框：光晕只在矩形外侧；8 件 = 4 圆角角块(带内侧 mask) + 4 边条。
function buildMarkerGlowSlices(parent, w, h, S, oMin, oMax) {
  // r59-D：oMin/oMax 可由 owner 指定（注意力框 0.62↔0.85 正弦呼吸；胶囊沿用 0.35↔0.85）
  try {
    if (!GLOW_ASSETS) return null;
    var A = GLOW_ASSETS.marker;
    if (!A) return null;
    S = S || 1;
    var u = unionFrame();
    var W = (w == null) ? u.w : w, H = (h == null) ? u.h : h;
    var wrap = mkLayerView($.NSMakeRect(0, 0, W, H));
    parent.addSubview(wrap);            // 在 core 轮廓之前加入 → 光晕永远在描边之下
    var c = A.c, e = A.e;
    var s = {
      c: [sliceView(c[0], wrap, [0, 0, 10, 10]), sliceView(c[1], wrap, [0, 0, 10, 10]),
          sliceView(c[2], wrap, [0, 0, 10, 10]), sliceView(c[3], wrap, [0, 0, 10, 10])],
      t: sliceView(e.t, wrap, [0, 0, 10, 10]), b: sliceView(e.b, wrap, [0, 0, 10, 10]),
      l: sliceView(e.l, wrap, [0, 0, 10, 10]), r: sliceView(e.r, wrap, [0, 0, 10, 10])
    };
    for (var i = 0; i < 4; i++) if (!s.c[i]) { try { wrap.removeFromSuperview(); } catch (e2) {} return null; }
    if (!s.t || !s.b || !s.l || !s.r) { try { wrap.removeFromSuperview(); } catch (e2) {} return null; }
    var bLo = (oMin === null || oMin === undefined) ? GLOW_O_MIN : Number(oMin);
    var bHi = (oMax === null || oMax === undefined) ? GLOW_O_MAX : Number(oMax);
    r59BreathLast = addSineBreath(wrap.layer, bLo, bHi, RHYTHM_SEC, 'bl_sine_breath');
    if (!r59BreathLast) { addBreath(wrap.layer, bLo, bHi, RHYTHM_SEC); r59BreathLast = null; }
    return {wrap: wrap, s: s, depth_pt: GLOW_DEPTH_PT * S,
            breath_lo: bLo, breath_hi: bHi,
            breath_kind: r59BreathLast ? 'sine' : 'triangle',
            breath_values: r59BreathLast ? r59BreathLast.values : null,
            breath_rel_change: r59BreathLast ? r59BreathLast.rel_change : Number(((bHi - bLo) / bHi).toFixed(5)),
            breath_sec: RHYTHM_SEC,
            corner_r_pt: 12 * S,
            side: 'outer', source: 'border', corner_px: 88, slices: 8};
  } catch (e) { ackErr = 'marker_glow:' + String(e).slice(0, 40); return null; }
}
function placeMarkerGlowSlices(c, g) {
  g = g || null;
  if (!g || !g.s) return;
  var D = g.depth_pt, Rm = g.corner_r_pt, T = D + Rm;
  var s = g.s;
  try {
    s.c[0].setFrame($.NSMakeRect(c.x - D, c.y + c.h + D - T, T, T));        // TL
    s.c[1].setFrame($.NSMakeRect(c.x + c.w + D - T, c.y + c.h + D - T, T, T)); // TR
    s.c[2].setFrame($.NSMakeRect(c.x - D, c.y - D, T, T));                    // BL
    s.c[3].setFrame($.NSMakeRect(c.x + c.w + D - T, c.y - D, T, T));          // BR
    s.t.setFrame($.NSMakeRect(c.x - D + T, c.y + c.h, c.w + 2 * D - 2 * T, D));   // 上（亮端贴矩形上边）
    s.b.setFrame($.NSMakeRect(c.x - D + T, c.y - D, c.w + 2 * D - 2 * T, D));     // 下
    s.l.setFrame($.NSMakeRect(c.x - D, c.y - D + T, D, c.h + 2 * D - 2 * T));     // 左
    s.r.setFrame($.NSMakeRect(c.x + c.w, c.y - D + T, D, c.h + 2 * D - 2 * T));   // 右
  } catch (e) { ackErr = 'marker_glow_place:' + String(e).slice(0, 40); }
}

// ---------------------------------------------------------------- 操作态组件 A：pill（两行 + HUD）
function buildBorders() {
  for (var i = 0; i < borders.length; i++) {
    try { borders[i].win.orderOut(null); borders[i].win.close(); } catch (e) {}
  }
  borders = [];
  var p = pal(cfg.theme);
  for (var j = 0; j < screens.length; j++) {
    var s = screens[j];
    var x = s.x + FRAME_INSET_PT, y = s.y + FRAME_INSET_PT, w = s.w - 2 * FRAME_INSET_PT, h = s.h - 2 * FRAME_INSET_PT;
    if (w < 8 || h < 8) continue;
    var win = mkWindow(x, y, w, h);
    var root = mkLayerView($.NSMakeRect(0, 0, w, h));
    win.setContentView(root);
    // r35：全屏提示框内侧光晕（光源=框线，向屏内衰减；窗口已内缩 1pt，结构上无屏外发光）
    var frameGlow = buildFrameInnerGlow(root, w, h);
    // r74：外层柔光（更宽的高斯尾，见 FRAME_GLOW_HALO_*）。先加柔光再加主光晕 -> 柔光永远在最底层。
    var frameHalo = buildFrameInnerGlow(root, w, h, FRAME_GLOW_HALO_SCALE, FRAME_CORNER_R_PT,
                                        FRAME_GLOW_HALO_O_MIN, FRAME_GLOW_HALO_O_MAX);
    // r76：第三层超柔光（更宽的高斯尾，见 FRAME_GLOW_ULTRA_*）——外围加宽，不加贴边细线
    var frameUltra = buildFrameInnerGlow(root, w, h, FRAME_GLOW_ULTRA_SCALE, FRAME_CORNER_R_PT,
                                         FRAME_GLOW_ULTRA_O_MIN, FRAME_GLOW_ULTRA_O_MAX);
    root.layer.setBorderWidth(FRAME_BORDER_PT);          // r75：1.8pt 单层细框（不再叠第二层内细线）
    try { root.layer.setCornerRadius(FRAME_CORNER_R_PT); root.layer.setMasksToBounds(true); } catch (e) {}
    root.layer.setBorderColor(cgColor(p.border, FRAME_BORDER_ALPHA));   // r75：0.42，只留柔和泛光
    // 呼吸：CA 自己跑（batch-1 每帧 JS setOpacity 是 2.6% CPU 的主因）
    // r76：整框层 0.66↔1.0/2.8s → 0.58↔1.0/1.6s（三角波 dur=RHYTHM_SEC/2）；与两层光晕同相 -> 合成摆幅最大
    addBreath(root.layer, FRAME_ROOT_O_MIN, FRAME_ROOT_O_MAX, RHYTHM_SEC / 2);
    // HUD 角标刻线：每屏四角（r74：0.55→0.72，随框线同步提亮）
    addCornerTicks(root, w, h, 26, 1.5, p.accent, 0.55, FRAME_CORNER_TICK_INSET_PT);   // r75：角标 0.55
    win.setAlphaValue(0);
    borders.push({win: win, root: root, screen: j, frameGlow: frameGlow, frameHalo: frameHalo, frameUltra: frameUltra});
  }
}
// r51：胶囊外侧光晕（光源=胶囊描边，只向描边外侧衰减）——复用注意力框的 9-slice 介质与呼吸。
// 内部 0 光：角块带圆角内侧 mask、边条整体落在内容矩形之外；parent = 已外扩 PILL_GLOW_PAD_PT 的 canvas。
function buildPillOuterGlow(parent, w, h, S, oMin, oMax) {
  if (envStr('BL_PILL_GLOW_OFF', '') === '1') return null;   // r51 取证开关：渲染「发光层关闭态」
  var g = null;
  try { g = buildMarkerGlowSlices(parent, w, h, S || 1, oMin, oMax); }
  catch (e) { ackErr = 'pill_glow_outer:' + String(e).slice(0, 40); return null; }
  if (!g) { if (!ackErr) ackErr = 'pill_glow_outer:no-asset'; return null; }
  g.side = 'outer';
  g.source = 'border';
  g.owner = 'pill';
  return g;
}
// r44：漫画气泡尾巴 = 预渲染 RGBA PNG（4x，填充/描边取当前主题 palette，与胶囊同源）。
// 按 cfg.theme 选资产；未知主题兜底 deepseek。失败一律 fail-open（返回 null，气泡本体仍可用）。
function palKeyName() {
  try { return PALETTES[cfg.theme] ? String(cfg.theme) : 'deepseek'; } catch (e) { return 'deepseek'; }
}

function buildPill() {
  if (pill && pill.whale) unregisterWhaleView(pill.whale);
  var s = screens.length ? screens[0] : {vx: 0, vy: 0, vw: 1440, vh: 900};
  var w = 220, h = PILL_H;
  var x = s.vx + (s.vw - w) / 2;
  var y = s.vy + s.vh - 18 - h;
  // r51：窗口四边各外扩 PILL_GLOW_PAD_PT(pt)，内容矩形内偏移同量 -> 屏幕上胶囊可见位置不变
  var PG = PILL_GLOW_PAD_PT;
  var win = mkWindow(x - PG, y - PG, w + 2 * PG, h + 2 * PG);
  var outer = mkLayerView($.NSMakeRect(0, 0, w + 2 * PG, h + 2 * PG));
  win.setContentView(outer);
  // r51：外侧光晕（光源=胶囊描边）先加入、root 后加入 -> 光晕永远在内容与描边之下
  var glow = buildPillOuterGlow(outer, w + 2 * PG, h + 2 * PG, 1, PILL_GLOW_O_MIN, PILL_GLOW_O_MAX);
  if (glow) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, glow);
  // r74：外层柔光（更宽高斯尾，见 PILL_GLOW_HALO_*），同样在 root 之下、主光晕之上
  var glowHalo = buildPillOuterGlow(outer, w + 2 * PG, h + 2 * PG, PILL_GLOW_HALO_SCALE,
                                    PILL_GLOW_HALO_O_MIN, PILL_GLOW_HALO_O_MAX);
  if (glowHalo) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, glowHalo);
  // r76：第三层超柔光（最外围、最淡），随同周期呼吸 —— 只加宽高斯尾，不加贴边细线
  var glowUltra = buildPillOuterGlow(outer, w + 2 * PG, h + 2 * PG, PILL_GLOW_ULTRA_SCALE,
                                     PILL_GLOW_ULTRA_O_MIN, PILL_GLOW_ULTRA_O_MAX);
  if (glowUltra) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, glowUltra);
  var root = mkLayerView($.NSMakeRect(PG, PG, w, h));
  outer.addSubview(root);
  var p = pal(cfg.theme);
  try { root.layer.setMasksToBounds(true); } catch (e) {}
  root.layer.setCornerRadius(13);
  root.layer.setBackgroundColor(cgColor(p.bg, p.bg[3]));
  root.layer.setBorderWidth(PILL_BORDER_PT);            // r75：1.4pt
  root.layer.setBorderColor(cgColor(p.border, 0.72));   // r34 主色 #5686FE（r75：0.72，去实线感）
  // r34：分层背景（顶部 1.2pt 高光 + 底部 1pt 暗边），模拟纵向微渐变，不依赖 CAGradientLayer
  var sheen = mkLayerView($.NSMakeRect(1, h - 3.0, w - 2, 1.8));
  sheen.layer.setBackgroundColor(cgColor(p.accent, 0.16));   // r75：顶部反光 0.30→0.16
  root.addSubview(sheen);
  var foot = mkLayerView($.NSMakeRect(1, 0.8, w - 2, 1.0));
  foot.layer.setBackgroundColor(cgColor(p.deep || p.border, 0.42));   // r75：0.55→0.42
  root.addSubview(foot);
  // r68-B：胶囊禁止四角取景框（L 形角标）——PILL_CORNER_TICKS=0 时连创建都不发生；胶囊只留呼吸光晕+文字。
  var ticks = PILL_CORNER_TICKS ? addCornerTicks(root, w, h, 10, 1.3, p.accent, 0.85, 4) : [];
  // r59-C：跑马灯（扫光/shimmer）默认关闭 —— 用户要求胶囊动效只保留「呼吸光晕 + 小尾巴」。
  // 回滚开关：BL_PILL_MARQUEE_ON=1（仅回滚/取证用，产品默认 0）。
  var sweep = null;
  if (PILL_MARQUEE_ON) {
    sweep = mkLayerView($.NSMakeRect(-34, 4, 34, h - 8));
    sweep.layer.setBackgroundColor(cgColor(p.accent, 0.10));
    root.addSubview(sweep);
    addSweep(sweep.layer, w, h, SWEEP_PILL_SEC);
  }
  // r68-A（用户 2026-11-24 报：胶囊长出了注意力框气泡的小尾巴）：胶囊**不再**创建任何气泡尾巴/
  var ptail = null, ptailAnim = 0;
  // 状态点（首行左侧、鲸鱼之前；呼吸 = 半基频 1.0s）
  var dot = mkLayerView($.NSMakeRect(PILL_LEFT_DOT_X, h - 19, 5, 5));
  dot.layer.setCornerRadius(2.5);
  dot.layer.setBackgroundColor(cgColor(p.dot, 0.95));
  addBreath(dot.layer, 0.45, 1.0, RHYTHM_SEC / 2);
  root.addSubview(dot);
  var whale = buildWhale(root, h);
  var tx = whale ? WHALE_TEXT_X : WHALE_TEXT_X_FALLBACK;
  // line1：鲸鱼 + 她正在操作 · <App>（PingFang 12.5 粗，浅蓝白，单行尾部截断）
  var tf = $.NSTextField.alloc.initWithFrame($.NSMakeRect(tx, 23, w - tx - 14, 17));
  shimmerSet(tf, '她正在操作');
  tf.setBezeled(false);
  tf.setDrawsBackground(false);
  tf.setEditable(false);
  tf.setSelectable(false);
  tf.setTextColor(col(SHIMMER_TEXT[0], SHIMMER_TEXT[1], SHIMMER_TEXT[2], 1.0));
  var f1 = uiFont(12.5, true);
  if (f1) { try { tf.setFont(f1); } catch (e) {} }
  try { tf.setAlignment(0); } catch (e) {}
  try { tf.cell().setLineBreakMode(4); } catch (e) {}
  root.addSubview(tf);
  // line2：颜文字 + 中文状态说明（11.5 常规、更暗，与主行形成层级；单行截断）
  var face = $.NSTextField.alloc.initWithFrame($.NSMakeRect(tx, 7, w - tx - 14, 15));
  shimmerSet(face, '');
  face.setBezeled(false);
  face.setDrawsBackground(false);
  face.setEditable(false);
  face.setSelectable(false);
  // r73 颜色：与主行同源 DSH 深色蓝（#7D9ADE），只靠 alpha 0.72 压一档形成层级。
  // 必须严格暗于 SHIMMER_BAND(#8ABCFE)：否则扫光带叠到这一行会变成「压暗」而不是「点亮」。
  face.setTextColor(col(SHIMMER_TEXT[0], SHIMMER_TEXT[1], SHIMMER_TEXT[2], 0.72));
  var f2 = uiFont(11.5, false);
  if (f2) { try { face.setFont(f2); } catch (e) {} }
  // NSLineBreakByTruncatingTail：单行尾部截断，文字变长时鲸鱼位置不移动
  try { face.cell().setLineBreakMode(4); } catch (e) {}
  try { face.setAlignment(0); } catch (e) {}
  root.addSubview(face);
  try { shimmerAttach(tf); shimmerAttach(face); } catch (eS) {}
  win.setAlphaValue(0);
  pillTfVal = ''; pillFaceVal = '';
  return {win: win, outer: outer, glow: glow, glowHalo: glowHalo, glowUltra: glowUltra, pad: PG, root: root,
          dot: dot, whale: whale, tf: tf, face: face, sheen: sheen, foot: foot,
          ticks: ticks, sweep: sweep, ptail: ptail, ptailAnim: ptailAnim, w: w, h: h};
}
function layoutPill(w) {
  if (!pill) return;
  var h = pill.h;
  var s = screens.length ? screens[0] : {vx: 0, vy: 0, vw: 1440, vh: 900};
  var x = s.vx + (s.vw - w) / 2;
  var y = s.vy + s.vh - 18 - h;
  var oldW = pill.w || w;
  pill.w = w;
  var PG = pill.pad || PILL_GLOW_PAD_PT;
  pill.win.setFrameDisplay($.NSMakeRect(x - PG, y - PG, w + 2 * PG, h + 2 * PG), true);
  // r34：文字长度变化时宽度平滑过渡 —— 窗口先到目标尺寸，root 的 bounds 挂一次 0.18s CA 动画
  if (oldW !== w && pill.root) {
    try {
      var fr = nrv($.NSMakeRect(0, 0, oldW, h)), to = nrv($.NSMakeRect(0, 0, w, h));
      if (fr && to) {
        var a = $.CABasicAnimation.animationWithKeyPath('bounds');
        a.setFromValue(fr); a.setToValue(to); a.setDuration(0.18);
        a.setRemovedOnCompletion(true);
        var tfw = easeOutSpring(); if (tfw) a.setTimingFunction(tfw);
        pill.root.layer.addAnimationForKey(a, 'bl_pill_w');
      }
    } catch (e) {}
  }
  var tx = pill.whale ? WHALE_TEXT_X : WHALE_TEXT_X_FALLBACK;
  if (pill.outer) pill.outer.setFrame($.NSMakeRect(0, 0, w + 2 * PG, h + 2 * PG));
  pill.root.setFrame($.NSMakeRect(PG, PG, w, h));
  pill.tf.setFrame($.NSMakeRect(tx, 23, w - tx - 14, 17));
  pill.face.setFrame($.NSMakeRect(tx, 7, w - tx - 14, 15));
  if (pill.sheen) pill.sheen.setFrame($.NSMakeRect(1, h - 3.0, w - 2, 1.8));
  if (pill.foot) pill.foot.setFrame($.NSMakeRect(1, 0.8, w - 2, 1.0));
  if (pill.glow) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, pill.glow);
  if (pill.glowHalo) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, pill.glowHalo);
  if (pill.glowUltra) placeMarkerGlowSlices({x: PG, y: PG, w: w, h: h}, pill.glowUltra);
  // 四角刻线重排（ticks 是 [hb,vb] × 4，顺序与 addCornerTicks 的 offs 一致）
  var inset = 4, len = 10, th = 1.3;
  var offs = [[0, 0], [1, 0], [0, 1], [1, 1]];
  for (var i = 0; i < offs.length; i++) {
    var right = offs[i][0], top = offs[i][1];
    var hb = pill.ticks[i * 2], vb = pill.ticks[i * 2 + 1];
    if (!hb || !vb) continue;
    hb.setFrame($.NSMakeRect(right ? (w - inset - len) : inset, top ? (h - inset - th) : inset, len, th));
    vb.setFrame($.NSMakeRect(right ? (w - inset - th) : inset, top ? (h - inset - len) : inset, th, len));
  }
  if (pill.sweep) {
    pill.sweep.setFrame($.NSMakeRect(-34, 4, 34, h - 8));
    addSweep(pill.sweep.layer, w, h, SWEEP_PILL_SEC);
  }
  if (pill.ptail) {
    pill.ptail.setFrame($.NSMakeRect(PG + Math.round(w * 0.30) - 24 / 2,
                                     PG - 13 + 0.9,
                                     24, 13));
  }
}
function updatePillText() {
  if (!pill) return;
  var appName = cfg.app ? String(cfg.app) : helperApp;
  appName = appName ? appName.slice(0, 16) : '';
  var txt = appName ? ('她正在操作 · ' + appName) : '她正在操作';
  var faceTxt = pillFaceVal || '';
  if (txt === pillTfVal && faceTxt === pillFaceLayout && pill.w > 0) {
    return;
  }
  pillFaceLayout = faceTxt;
  pillTfVal = txt;
  var s = screens.length ? screens[0] : {vx: 0, vy: 0, vw: 1440, vh: 900};
  var tx = pill.whale ? WHALE_TEXT_X : WHALE_TEXT_X_FALLBACK;
  var tw1 = textWidth(txt, 12.5);
  var tw2 = faceTxt ? textWidth(faceTxt, 11.5) : 0;
  var cap = Math.max(220, Math.floor(s.vw * 0.40));   // 不超过屏宽 40%
  var tw = Math.max(176, Math.min(Math.min(470, cap), Math.max(tw1, tw2) + tx + 14));
  if (pill.w !== tw || pill.h !== PILL_H) layoutPill(tw);
  shimmerSet(pill.tf, txt);
  if (faceTxt) {
    shimmerSet(pill.face, faceTxt);
    pillFaceVal = faceTxt;
  }
}
// 状态 → 颜文字：faces 来自 daemon（STATUS_FACES[key]），本地按 2.6s 轮换，避免每帧写文件
function applyStatus(stStatus) {
  // 先算状态（无胶囊时也必须写 pillFaceEmoji，供胶囊文案同源）
  var hasPill = !!pill;
  var stt = (stStatus && typeof stStatus === 'object') ? stStatus : null;
  var key = stt ? String(stt.key || '') : '';
  var faces = [];
  try {
    if (stt && stt.faces && stt.faces.length) {
      for (var i = 0; i < stt.faces.length; i++) faces.push(String(stt.faces[i]));
    }
  } catch (e) {}
  if (!faces.length) {
    faces = stt && stt.face ? [String(stt.face)] : ['(・_・)'];
  }
  pillStatusKey = key;
  pillFaces = faces;
  var face = stt && stt.face ? String(stt.face) : (faces[0] || '(・_・)');
  var text = stt && stt.text ? String(stt.text) : '';
  var emo = (stt && stt.emotion && typeof stt.emotion === 'object') ? stt.emotion : null;
  var eface = (emo && emo.face) ? String(emo.face) : face;
  var etext = (emo && emo.text) ? String(emo.text) : text;
  // r59 接口契约：stt.result = {kind,face,text,ts(ms),hold_ms} —— (now-ts)<hold_ms 期间优先显示 result.face/text；
  // 过期/缺失/解析异常 -> 完全回落到 rotateFace 轮换（fail-open：只忽略 result，不影响正常渲染）。
  var res = null, resActive = 0;
  try {
    var rr = (stt && stt.result && typeof stt.result === 'object') ? stt.result : null;
    if (rr) {
      var rts = Number(rr.ts), hold = Number(rr.hold_ms);
      if (!isFinite(hold) || hold <= 0) hold = 2500;
      if (isFinite(rts) && (Date.now() - rts) < hold) {
        res = {kind: String(rr.kind || ''), face: String(rr.face || ''), text: String(rr.text || '')};
        resActive = 1;
      }
    }
  } catch (e) { res = null; resActive = 0; }
  pillResult = res; pillResultActive = resActive;
  if (resActive && res) {
    if (res.face) { eface = res.face; face = res.face; }
    if (res.text) { etext = res.text; text = res.text; }
  }
  pillFaceEmoji = eface;   // r64-B4：单点写入，气泡读同一值（同源同步）
  pillStatusText = text;
  var line = etext ? (eface + '  ' + etext) : eface;
  if (line !== pillFaceVal) {
    pillFaceVal = line;
    pillFaceLayout = '';
    if (hasPill) {
      try { shimmerSet(pill.face, line); } catch (e) {}
      try { updatePillText(); } catch (e) {}   // r74：同步重排宽度，状态/颜文字变化必刷新
    }
    try { lastAck = Date.now(); writeAck(); } catch (e) {}
  }
}
function rotateFace() {
  // 轮换写入 pillFaceEmoji（胶囊文案唯一来源）
  if (!pillFaces.length) return;
  if (pillResultActive) return;   // r59：result 槽未过期时不被轮换覆盖
  var face = pillFaces[Math.floor(Date.now() / 2600) % pillFaces.length];
  pillFaceEmoji = face;
  // r74：第二行 = 颜文字 + 状态文案（以前只写颜文字会把中文状态行抹掉，故被 !pillStatusText 关掉）。
  var line = pillStatusText ? (face + '  ' + pillStatusText) : face;
  if (pill && line !== pillFaceVal) {
    pillFaceVal = line;
    pillFaceLayout = '';
    try { shimmerSet(pill.face, line); } catch (e) {}
    try { lastAck = Date.now(); writeAck(); } catch (e) {}
  }
}

// ---------------------------------------------------------------- 显隐 / 生命周期
function destroyChrome() {
  stopWhalePlayback();
  // 结束即销毁窗口对象（不保留 orderOut 的隐藏窗口）：ack.wins 语义 = 可见窗口数，结束后 0
  for (var i = 0; i < borders.length; i++) {
    try { borders[i].win.orderOut(null); borders[i].win.close(); } catch (e) {}
  }
  borders = [];
  if (pill) {
    try { pill.win.orderOut(null); pill.win.close(); } catch (e) {}
    pill = null;
  }
  pillTfVal = ''; pillFaceVal = ''; pillFaces = []; pillStatusKey = '';
  try { lastAck = Date.now(); writeAck(); } catch (e) {}
}
function ensureChrome() {
  if (!pill || !borders.length || lastScreensSig === '') {
    lastScreensSig = '';
    rebuildIfNeeded();
  }
}
function showChrome() {
  ensureChrome();
  for (var i = 0; i < borders.length; i++) {
    try { borders[i].win.orderFront(null); } catch (e) {}
  }
  if (pill) { try { pill.win.orderFront(null); } catch (e) {} }
}
function rebuildIfNeeded() {
  var cur = screenList();
  var sig = [];
  for (var i = 0; i < cur.length; i++) {
    sig.push([cur[i].x, cur[i].y, cur[i].w, cur[i].h].join(','));
  }
  var newsig = sig.join('|');
  if (newsig === lastScreensSig && pill && borders.length) { screens = cur; return; }
  screens = cur;
  lastScreensSig = newsig;
  buildBorders();
  if (pill) { try { pill.win.orderOut(null); pill.win.close(); } catch (e) {} }
  pill = buildPill();
  updatePillText();
}

rebuildIfNeeded();

// 显隐过渡：200ms 内逐帧跑；稳态零 JS 层写入（呼吸/扫光/脉冲都由 CA 驱动）
function setChrome(on) {
  targetPresence = on ? 1.0 : 0.0;
  if (on) {
    showChrome();
    for (var i = 0; i < borders.length; i++) {
      try { borders[i].win.setAlphaValue(presence * cfg.opacity); } catch (e) {}
    }
    if (pill) { try { pill.win.setAlphaValue(presence * cfg.opacity); } catch (e) {} }
  } else {
    tVisible = 0;
  }
}
function applyState(st) {
  lastGood = Date.now();
  var md = String(st.mode || 'off');
  var on = (md === 'active' && !st.paused);
  if (typeof st.seq === 'number') seq = st.seq;
  if (typeof st.idle_sec === 'number' && st.idle_sec > 0) cfg.idleSec = st.idle_sec;
  if (typeof st.max_sec === 'number' && st.max_sec > 0) cfg.maxSec = st.max_sec;
  var themeBefore = cfg.theme;
  if (st.theme) cfg.theme = String(st.theme);
  if (typeof st.opacity === 'number') cfg.opacity = Math.max(0.2, Math.min(1.0, st.opacity));
  cfg.app = st.app ? String(st.app) : '';
  if (on && Date.now() - Number(st.t_ms || 0) > (cfg.idleSec + 10) * 1000) on = false;
  if (themeBefore !== cfg.theme) {
    // 主题/App 变化：重建窗口组以换色（低频，不计入稳态成本）
    if (pill) { try { pill.win.orderOut(null); pill.win.close(); } catch (e) {} }
    pill = null; borders = []; lastScreensSig = '';
    if (on) { showChrome(); }
  }
  if ((on ? 1.0 : 0.0) !== targetPresence) setChrome(on);
  // 状态颜文字：即使正在渐隐收尾也先更新（结束帧显示「完成收尾」颜文字）
  applyStatus(st.status);
  if (!on) {
    if (pill && targetPresence === 0) updatePillText();
    return;
  }
  updatePillText();
  try { lastAck = Date.now(); } catch (e) {}
}
function chromeVisibleWins() {
  // 语义：可见窗口数（pill 1 + 每屏 1 边框；destory 后一律 0）
  return (pill ? 1 : 0) + borders.length;
}
function writeAck() {
  var frameGlowOn = 0;
  try { frameGlowOn = (borders.length && borders[0].frameGlow) ? 1 : 0; } catch (e) {}
  writeText(ACK_PATH, JSON.stringify({
    v: 1, seq: seq, t_ms: Date.now(), t_visible: tVisible, mode: mode,
    wins: chromeVisibleWins(), screens: screens.length,
    helper_pid: PID, alive_ms: Date.now() - T_START, cpu_pct: 0,
    sharing: SHARE_FORCE ? 'readonly' : 'none',
    status_key: pillStatusKey, face: pillFaceVal, faces_n: pillFaces.length,
    status_text: pillStatusText,
    pill_face_emoji: pillFaceEmoji,
    err: ackErr, anim_props: animProps,
    fade_out_ms: FADE_OUT_MS, cpu_cap_pct: 1.5,
    theme: cfg.theme, deepseek_primary: '#5686FE', same_primary_all: 1,
    rhythm_sec: RHYTHM_SEC, phase_half_sec: PHASE_HALF_SEC,
    pill_glow_sec: RHYTHM_SEC,
    pill_inner_glow: 0,
    pill_glow: (pill && pill.glow) ? 1 : 0,
    pill_glow_side: 'outer',
    pill_glow_source: 'border',
    pill_glow_mode: GLOW_SLICE_MODE,
    pill_glow_opacity_min: PILL_GLOW_O_MIN,
    pill_glow_opacity_max: PILL_GLOW_O_MAX,
    pill_glow_rel_change: Number(((PILL_GLOW_O_MAX - PILL_GLOW_O_MIN) / PILL_GLOW_O_MAX).toFixed(5)),
    pill_glow_breath_sec: RHYTHM_SEC,
    pill_glow_breath_kind: 'sine',
    pill_glow_halo_scale: PILL_GLOW_HALO_SCALE,
    pill_glow_halo_opacity_min: PILL_GLOW_HALO_O_MIN,
    pill_glow_halo_opacity_max: PILL_GLOW_HALO_O_MAX,
    pill_glow_ultra_scale: PILL_GLOW_ULTRA_SCALE,
    pill_glow_ultra_opacity_min: PILL_GLOW_ULTRA_O_MIN,
    pill_glow_ultra_opacity_max: PILL_GLOW_ULTRA_O_MAX,
    pill_glow_radius_max_pt: Number((GLOW_DEPTH_PT * PILL_GLOW_ULTRA_SCALE).toFixed(1)),
    pill_glow_edges: 1,
    pill_glow_pad_pt: PILL_GLOW_PAD_PT,
    pill_outer_edges: 1,
    glow_mode: GLOW.mode,
    glow_impl: 'single analytic master PNG + 9-slice (4 corner blocks 1:1, 4 edge strips stretched); 无 borderWidth 叠圈',
    glow_slice_mode: GLOW_SLICE_MODE,
    glow_asset_master: 'master18.png+master12.png',
    glow_asset_hash: GLOW_ASSET_HASH,
    glow_master_18: GLOW_MASTER_18,
    glow_master_12: GLOW_MASTER_12,
    glow_corner_px: GLOW_CORNER_PX,
    glow_corner_px_1to1: 1,
    glow_edge_strip_px: GLOW_EDGE_STRIP_PX,
    glow_depth_pt: GLOW_DEPTH_PT,
    glow_sigma_pt: GLOW_SIGMA_PT,
    glow_peak_alpha: GLOW_PEAK_A,
    glow_slice_parts: 8,
    glow_slice_corners: 4,
    glow_slice_edges: 4,
    glow_slice_parts_total: 16,
    glow_square_variant_corners: 4,
    glow_pill_sprite: 1,
    glow_radius_min: GLOW_R_MIN, glow_radius_max: GLOW_R_MAX,
    glow_opacity_min: GLOW_O_MIN, glow_opacity_max: GLOW_O_MAX,
    glow_layers: 3, glow_layers_total: 3, glow_layers_pill: 3,
    glow_borderwidth_breath: 0, glow_hard_edges: 0, glow_shadow_anim: GLOW.shadowAnim,
    glow_sec: RHYTHM_SEC, glow_err: GLOW.err,
    outline_pt: 1.0, outline_count: 1,
    glow_media: '9-slice from one analytic master PNG (corner blocks 1:1, edge strips stretched along edge)',
    frame_inner_glow: frameGlowOn,
    frame_inset_pt: FRAME_INSET_PT,
    frame_covers_screen: (FRAME_INSET_PT <= 1) ? 1 : 0,
    frame_screen_rect: (screens.length ? [screens[0].x, screens[0].y, screens[0].w, screens[0].h] : null),
    frame_screen_source: 'NSScreen.frame(full)',
    frame_glow_side: 'inner',
    frame_glow_source: 'border',
    frame_glow_radius_pt: FRAME_GLOW_DEPTH_PT,
    frame_glow_depth_pt: FRAME_GLOW_DEPTH_PT,
    frame_glow_sigma_pt: FRAME_GLOW_SIGMA_PT,
    frame_glow_opacity_min: FRAME_GLOW_O_MIN,
    frame_glow_opacity_max: FRAME_GLOW_O_MAX,
    frame_glow_rel_change: Number(((FRAME_GLOW_O_MAX - FRAME_GLOW_O_MIN) / FRAME_GLOW_O_MAX).toFixed(5)),
    frame_glow_breath_sec: RHYTHM_SEC,
    frame_glow_breath_kind: 'sine',
    frame_root_breath_min: FRAME_ROOT_O_MIN,
    frame_root_breath_max: FRAME_ROOT_O_MAX,
    frame_root_breath_sec: RHYTHM_SEC,
    frame_glow_halo_scale: FRAME_GLOW_HALO_SCALE,
    frame_glow_halo_opacity_min: FRAME_GLOW_HALO_O_MIN,
    frame_glow_halo_opacity_max: FRAME_GLOW_HALO_O_MAX,
    frame_glow_ultra_scale: FRAME_GLOW_ULTRA_SCALE,
    frame_glow_ultra_opacity_min: FRAME_GLOW_ULTRA_O_MIN,
    frame_glow_ultra_opacity_max: FRAME_GLOW_ULTRA_O_MAX,
    frame_glow_radius_max_pt: Number((GLOW_DEPTH_PT * FRAME_GLOW_ULTRA_SCALE).toFixed(1)),
    frame_glow_slices: 8,
    frame_corner_radius_pt: FRAME_CORNER_R_PT,
    frame_tick_inset_pt: FRAME_CORNER_TICK_INSET_PT,
    whale: (pill && pill.whale) ? 1 : 0, whale_frames: WHALE_FRAMES,
    whale_tint: 1, whale_color_mode: WHALE_TINT_MODE,
    whale_color_light: WHALE_COLOR_LIGHT, whale_color_deep: WHALE_COLOR_DEEP,
    whale_tint_asset_px: WHALE_ASSET_PX, whale_px: WHALE_PX, whale_x: WHALE_X,
    whale_frame_y: Math.round(WHALE_FRAME_Y * 100) / 100, whale_align_cy: WHALE_ALIGN_CY,
    whale_loop_sec: WHALE_LOOP_SEC, whale_asset: 'running-whale@2x.png#frame0',
    whale_playback: whalePlayback,
    whale_frames_playing: whaleTimer ? WHALE_FRAMES : 0,
    whale_tick_sec: WHALE_TICK_SEC, whale_err: ackErr,
    anim_engine: 'core-animation', anim_mode: 'ca-basic-animations',
    // ---- r59（A-F + 情绪 result 槽）自证 ----
    r59: 'r59-visual',
    pill_tail: (pill && pill.ptail) ? 1 : 0,
    pill_tail_anim: (pill && pill.ptailAnim) ? 1 : 0,
    pill_tail_anim_sec: PILL_TAIL_SEC,
    pill_tail_anim_fps: Number((1 / PILL_TAIL_SEC).toFixed(2)),
    pill_tail_amp_pt: PILL_TAIL_AMP_PT,
    pill_tail_key: 'transform.translation.y',
    pill_tail_timer: 'none(core-animation render-server)',
    pill_marquee: PILL_MARQUEE_ON ? 1 : 0,
    pill_sweep_layer: (pill && pill.sweep) ? 1 : 0,
    result_active: pillResultActive,
    result_face: (pillResultActive && pillResult) ? pillResult.face : '',
    result_kind: (pillResultActive && pillResult) ? pillResult.kind : '',
    result_src: 'stt.result'
  }));
}

// ---------------------------------------------------------------- r37 离屏渲染证据
// overlay 窗口 sharingType=0（抓不到屏），故在 helper 内把**同一套 layer 组合**渲成 PNG。
// 全程不 orderFront（窗口不可见），不改变真实运行时的任何状态。
// r37：单一 master + 9-slice 的整幅证据（frame_whole / marker_whole）+ JSON

// r44：全屏操作提示框覆盖取证 —— 用真实 buildBorders 建出的窗口/视图（不 orderFront、窗口 alpha 保持 0），
// 量窗口矩形 vs NSScreen.frame 的四边 inset（期望全 0，±1pt 容差），并输出全屏 1x + 四角 90px 原始近景。
// r44：漫画气泡离屏取证（在 helper 内把同一套 layer 组合渲成 PNG；全程不 orderFront，不动运行时状态）
// 覆盖四种落位：above(tail=down) / below(tail=up) / inside_top(tail=up) / clamp(按框中心取向)，
// 并输出尾巴根部接缝、尖端-框体接缝的 1x 原始近景（后续由 Python 放大 2x/4x 供人工检视）。
// ---------------------------------------------------------------- r59 离屏取证（A/B/C/D/E/F 像素与数值）
// 全程不 orderFront、不动运行时可见状态：把真实构建出来的 layer 组合渲染成 PNG，由 Python 探针量像素。
// ---------------------------------------------------------------- r64-B1..B4 离屏取证（斜上方落位/斜尾/不闪/同源文字）
{
while (true) {
  var now = Date.now();
  // 轮询频率：注意力可见 30Hz；呼吸态 2Hz（CA 自己跑，无需高频）；显隐过渡期 30Hz（200ms 内平滑）
  // r28 CPU 分级：注意力可见/显隐过渡 10Hz；胶囊在场待机 6.7Hz（新注意力上报 ≤ ~220ms 被看到）；彻底隐藏 2Hz
  var interval = wantPresenceHigh() ? 150 : (targetPresence > 0 ? 150 : 500);
  if (now - lastRead >= interval) {
    lastRead = now;
    var txt = readText(STATE_PATH);
    var st = null;
    if (txt) { try { st = JSON.parse(txt); } catch (e) { st = null; } }
    if (st) {
      mode = (String(st.mode) === 'active' && !st.paused) ? 'active'
        : ((String(st.mode) === 'active' && !st.paused) ? 'active' : 'off');
      try { applyState(st); ackErr = ''; } catch (e) { ackErr = String(e).slice(0, 120); }
    } else if (now - lastGood > 300000) {
      break;
    }
  }
  // ① r71 看门狗：写入方（daemon/插件进程）已死 ⇒ state.json 不再更新，孤儿 helper 必须自杀，
  //    否则窗口会一直留在桌面上（真机 17:47 现场：PPID=1 的 osascript 存活 284s+）。
  if (now - lastWatchdog >= WATCHDOG_CHECK_MS) {
    lastWatchdog = now;
    var stMtime = stateMtimeMs();
    if (!stMtime || now - stMtime > WATCHDOG_STALE_MS) {
      try { destroyChrome(); } catch (e) {}
      try { writeAck(); } catch (e) {}
      break;
    }
  }
  // ② r71 有界寿命：连续 active 超过 cfg.maxSec（state.max_sec，daemon 写 600s）立即淡出退出。
  //    旧实现 daemon 写 max_sec=0 ⇒ 永不过期；现在 helper 自己兜住绝对上限。
  if (mode === 'active') {
    if (!activeSince) activeSince = now;
    if (cfg.maxSec > 0 && now - activeSince > cfg.maxSec * 1000) {
      try { destroyChrome(); } catch (e) {}
      try { writeAck(); } catch (e) {}
      break;
    }
  } else {
    activeSince = 0;
  }
  // 200ms 显隐过渡（仅切换期间逐帧，结束 220ms 内干净）
  var step = 0.12;
  if (presence < targetPresence) presence = Math.min(targetPresence, presence + step);
  else if (presence > targetPresence) presence = Math.max(targetPresence, presence - step);
  // 只在「alpha 真的变了」时写窗口属性：稳态零 setAlphaValue（round19 CPU 回归的主因）
  if (targetPresence > 0) {
    if (Math.abs(presence - lastAlphaPresence) > 0.002) {
      lastAlphaPresence = presence;
      var alpha = presence * cfg.opacity;
      for (var bi = 0; bi < borders.length; bi++) {
        try { borders[bi].win.setAlphaValue(alpha); } catch (e) {}
      }
      if (pill) { try { pill.win.setAlphaValue(alpha); } catch (e) {} }
    }
    if (presence > 0.02 && tVisible === 0) { tVisible = now; lastAck = now; writeAck(); }
  } else if (presence <= 0.001) {
    if (pill || borders.length) destroyChrome();
  } else {
    if (Math.abs(presence - lastAlphaPresence) > 0.002) {
      lastAlphaPresence = presence;
      var alpha2 = presence * cfg.opacity;
      for (var bj = 0; bj < borders.length; bj++) {
        try { borders[bj].win.setAlphaValue(alpha2); } catch (e) {}
      }
      if (pill) { try { pill.win.setAlphaValue(alpha2); } catch (e) {} }
    }
  }
  // round19c CPU：daemon 已给 app（state.app）时不再额外查 NSWorkspace；仅 app 未知时 8s 兜底
  if (targetPresence > 0 && !cfg.app && now - lastFront >= 8000) {
    lastFront = now;
    helperApp = frontAppName();
    updatePillText();
  }
  if (pill && pillFaces.length > 1 && !pillResultActive && now - lastFaceTick >= 900) {
    lastFaceTick = now;
    rotateFace();
  }
  // r59-E：气泡动尾字符每 250ms 轻变（复用主循环定时器，不新开 timer）
  // r28：ack 心跳 300ms（远小于 daemon ACK_STALE_MS=2000，且满足「ack 每 ~300ms 更新」验收）；
  // 只写一个小 JSON，15Hz 轮询下 CPU 实测仍 <0.5%（见 r28 报告 CPU 采样）
  if (now - lastAck >= 300) { lastAck = now; writeAck(); }
  $.NSRunLoop.currentRunLoop.runUntilDate(
    $.NSDate.dateWithTimeIntervalSinceNow(interval / 1000.0));
}
function wantPresenceHigh() {
  // r28：只要还有可见内容（胶囊/边框/注意力/过渡）就 15Hz 轮询，注意力上报 ack 延迟 ≤ ~130ms；
  // 完全不显示后才回 500ms 兜底（此时 daemon 若开新会话会先写 state，最多 500ms 被感知）
  return Math.abs(presence - targetPresence) > 0.001;
}
destroyChrome();
}
