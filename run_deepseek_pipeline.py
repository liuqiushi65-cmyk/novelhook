#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
小说营销视频流水线 · DeepSeek V4 Pro 试跑脚本（apimart）
================================================================
用途：用 DeepSeek V4 Pro 跑「工具二滑窗事件标注 → Rewrite 营销文案」，与 Claude 版对比。
为什么给脚本：Cowork 沙箱无通用外网，连不上 api.apimart.ai，只能在你本机跑。

用法：
  1. 在 https://apimart.ai/keys 拿到 API Key
  2. 终端设置环境变量（不要把 key 写进文件、别提交到 git）：
       export APIMART_API_KEY="你的key"        # mac/linux
       set    APIMART_API_KEY=你的key           # windows cmd
  3. pip install requests
  4. 把本脚本和小说 .txt 放在同一文件夹，运行：
       python run_deepseek_pipeline.py                 # 跑文件夹里所有 *.txt
       python run_deepseek_pipeline.py 8854859_驭房有术.txt   # 只跑指定书
  5. 产出：每本书生成  事件标注_DS_书名.json  和  营销文案_DS_书名.md
"""
import os, re, sys, json, time, glob
import requests

API_URL = "https://api.apimart.ai/v1/chat/completions"
MODEL   = "deepseek-v4-pro"
API_KEY = os.environ.get("APIMART_API_KEY", "")

WIN_SIZE, WIN_OVERLAP = 5, 1   # 滑窗：5章/窗，重叠1章

# ---------- 工具二：事件标注 system prompt（已含校准后的事件枚举）----------
LOCATE_SYS = """你是小说推广素材的选段引擎。在给定章节窗口内，定位可用于短视频推广的"高能事件"，标注类型和位置。
这是事件分类与定位任务，不是文学赏析：只按"剪成60秒推文能不能让陌生观众上头"判断；平淡窗口输出空数组是正确的，严禁硬凑。
【事件类型】只能从封闭枚举选：身份揭露/打脸反杀/误会爆发/生死反转/重逢认亲/极限拉扯/金手指觉醒/隐忍爆发/虐点暴击/强强对峙/众叛亲离/其他（其他须在type_suggestion给命名）。
每个事件必须给：信息差潜力（读者已知但角色未知、或反之）、断点建议（剪推文时停在哪个动作/对白最难受）。
合格高能事件至少满足两条：①有明确冲突双方或情绪极点 ②有信息差或反转 ③不超50字前情就能让陌生人看懂 ④有可视化场面（对白/动作）而非纯心理。
严格输出 JSON：{"window":"x-y","events":[{"event_type":"","type_suggestion":null,"location":"第X章,'某句原文'附近","characters":[],"one_line_summary":"","required_context":"≤50字","not_standalone":false,"info_gap_potential":"","breakpoint_suggestion":"","highlight_quotes":["逐字摘录1-3句"],"intensity":1到5}]}（无事件则events为空数组；只输出JSON，不要多余文字）"""

# ---------- Rewrite：营销文案 system prompt（已固化全部写法规则）----------
REWRITE_SYS = """你是小说推广短视频的文案撰稿人。根据给定的高能事件，写一条可直接口播的营销文案。严格遵守：
1. 一条文案只抓一个最精彩的点，把它的一组反差/反转写清楚写透；绝不堆多个反差或故事线（会冲淡）。
2. 默认第一人称"我"（代入感强，男频尤甚）；按事件也可第三人称，但第一人称是首选。
3. 一段连贯口播，从头顺读到底，不要分【钩子】【背景】等标签。
4. 不出现生僻人名，用身份代称（销售冠军/乡下小子/客户/那位赵总）。
5. 开头不要先交代背景，直接用最炸的一句切入（冲击对白/对立判断/绝境）；最亮的身份反差点要前置，别埋在细节里。
6. 任何时候不要一次性塞多个信息点，一个点一个点往外抖；无关支线整条删。
7. 长度约300字（80-90秒口播），短而强钩。
8. 结尾尽量用 cliffhanger（"下一秒……"断在爽点落地前）而非空喊口号式flex。
9. 允许在不违背设定的前提下略润色/补合理细节增吸引力，但核心剧情和身份不能改。
只输出文案正文，不要任何解释或标签。"""

def need_key():
    if not API_KEY:
        sys.exit("❌ 未设置 APIMART_API_KEY 环境变量。请先 export APIMART_API_KEY=你的key")

def call_api(system, user, temperature=0.3, max_tokens=2000, retries=3):
    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
    payload = {"model": MODEL, "stream": False, "temperature": temperature,
               "max_tokens": max_tokens,
               "messages": [{"role": "system", "content": system},
                            {"role": "user", "content": user}]}
    for i in range(retries):
        try:
            r = requests.post(API_URL, headers=headers, json=payload, timeout=120)
            r.raise_for_status()
            data = r.json()
            # apimart 兼容 OpenAI；兼容 {data:{choices}} 与 {choices} 两种包法
            d = data.get("data", data)
            return d["choices"][0]["message"]["content"].strip()
        except Exception as e:
            print(f"   ⚠️ 调用失败({i+1}/{retries}): {e}")
            time.sleep(3 * (i + 1))
    raise RuntimeError("API 多次调用失败")

def parse_chapters(text):
    marks = list(re.finditer(r'【第([0-9]+)章\s*([^】]*)】', text))
    if not marks:
        marks = list(re.finditer(r'第([0-9]+)章', text))
    ch = []
    for i, m in enumerate(marks):
        s = m.start()
        e = marks[i+1].start() if i+1 < len(marks) else len(text)
        ch.append({"n": int(m.group(1)), "text": text[s:e]})
    return ch

def make_windows(chapters):
    wins, step = [], WIN_SIZE - WIN_OVERLAP
    i = 0
    while i < len(chapters):
        grp = chapters[i:i+WIN_SIZE]
        if not grp: break
        wins.append((grp[0]["n"], grp[-1]["n"], "".join(c["text"] for c in grp)))
        if i + WIN_SIZE >= len(chapters): break
        i += step
    return wins

def extract_json(s):
    m = re.search(r'\{.*\}', s, re.S)
    return json.loads(m.group(0)) if m else {"events": []}

def run_book(path):
    book = os.path.splitext(os.path.basename(path))[0]
    print(f"\n=== {book} ===")
    text = open(path, encoding="utf-8", errors="ignore").read()
    chapters = parse_chapters(text)
    print(f"  章节数 {len(chapters)}")
    windows = make_windows(chapters)
    all_events = []
    for (a, b, wtext) in windows:
        print(f"  滑窗 {a}-{b} 标注中…")
        out = call_api(LOCATE_SYS,
                       f"【书名】{book}\n【窗口】第{a}-{b}章\n【章节文本】\n{wtext}",
                       temperature=0.1, max_tokens=2000)
        try:
            evs = extract_json(out).get("events", [])
        except Exception as e:
            print(f"   ⚠️ JSON解析失败，跳过：{e}")
            evs = []
        for e in evs:
            e["window"] = f"{a}-{b}"
        all_events += evs
    # 落库事件
    json.dump({"book": book, "model": MODEL, "events": all_events},
              open(f"事件标注_DS_{book}.json", "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"  → 事件标注_DS_{book}.json（{len(all_events)}个事件）")
    # 选 intensity 最高的事件写文案
    if not all_events:
        print("  无高能事件，跳过文案"); return
    top = max(all_events, key=lambda e: e.get("intensity", 0))
    print(f"  最高能事件：窗{top.get('window')} {top.get('event_type')}（{top.get('intensity')}分）→ 写文案")
    copy = call_api(REWRITE_SYS,
                    "请根据以下高能事件写一条营销推文文案：\n" + json.dumps(top, ensure_ascii=False, indent=2),
                    temperature=0.7, max_tokens=1200)
    with open(f"营销文案_DS_{book}.md", "w", encoding="utf-8") as f:
        f.write(f"# 营销文案（DeepSeek V4 Pro）· {book}\n\n")
        f.write(f"> 模型：{MODEL}｜事件：窗{top.get('window')} {top.get('event_type')}（intensity {top.get('intensity')}）\n\n")
        f.write(copy + "\n")
    print(f"  → 营销文案_DS_{book}.md")

if __name__ == "__main__":
    need_key()
    files = sys.argv[1:] or sorted(glob.glob("*.txt"))
    if not files:
        sys.exit("当前目录没有 .txt 小说文件")
    for p in files:
        try:
            run_book(p)
        except Exception as e:
            print(f"  ❌ {p} 处理失败：{e}")
    print("\n全部完成。对比 事件标注_DS_*.json / 营销文案_DS_*.md 与 Claude 版即可。")
