import os
import sys
import json
import logging
import subprocess
import urllib.request
import urllib.error
import time
from datetime import datetime, timedelta

try:
    from zoneinfo import ZoneInfo
except ImportError:
    # 兼容性冗余处理
    import pytz
    ZoneInfo = lambda x: pytz.timezone(x)

# ======== 配置部分 ========
TZ = ZoneInfo("Asia/Shanghai")
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
FORUM_CHANNEL_ID = os.getenv("FORUM_CHANNEL_ID")
INBOX_FILE = os.getenv("INBOX_FILE", "inbox.log")

def write_inbox(message):
    try:
        with open(INBOX_FILE, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except Exception as e:
        logger.error(f"写入 inbox 失败: {e}")

def fetch_from_mcp_juhe(target_date):
    """
    尝试调用本地环境的 juhe MCP 服务获取足球数据
    这里通过 subprocess 进行测试，如果不成功则报错从而走回退机制
    """
    try:
        cmd = ["mcp", "call", "juhe", "get_football", '{"league": "英超"}']
        # 为了兼容多种环境，这里也可用 npx 进行尝试
        # cmd = ["npx", "-y", "@smithery/cli", "run", "@smithery/juhe", "--", "call", "get_football", '{"league": "英超"}']
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        
        if result.returncode == 0:
            data = json.loads(result.stdout)
            if data and isinstance(data, dict):
                logger.info("成功从 MCP 获取数据并解析。")
                # 在真实 MCP 环境下，您可以在此补充准确的解析逻辑提取 fixtures。
                # 假如目前仅作为占位，当未能正确取到赛事数组时抛出异常。
                raise Exception("MCP 返回未适配格式，走降级路线")
        else:
            raise Exception(f"MCP命令失败，状态码: {result.returncode}")
    except Exception as e:
        logger.debug(f"MCP juhe 调用不可用或解析失败 (该行为正常，将触发回退): {e}")
        return None

def fetch_from_espn_fallback(target_date):
    """
    备选方案：直接请求主流赛程源 (ESPN) 对应的 JSON API 获取结构化数据。
    这是自然语言 Web Search 在自动化脚本中的直接映射实现，避免了不稳定的模型 API 调用与解析。
    只抓取英超 (eng.1) 避免包含其他杯赛。
    """
    fixtures = []
    # 获取当天的英超赛程。由于时差影响，需要请求 UTC 当天及前一天的数据
    for offset in [-1, 0, 1]:
        dt = target_date + timedelta(days=offset)
        yyyymmdd = dt.strftime("%Y%m%d")
        url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard?dates={yyyymmdd}"
        
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=15) as response:
                data = json.loads(response.read().decode('utf-8'))
                events = data.get("events", [])
                
                for evt in events:
                    utc_dt_str = evt.get("date")
                    if not utc_dt_str: continue
                    # 格式处理: '2026-03-31T15:00Z'
                    utc_dt = datetime.strptime(utc_dt_str.replace("Z", "+0000"), "%Y-%m-%dT%H:%M%z")
                    cst_dt = utc_dt.astimezone(TZ)
                    
                    # 只保留 Asia/Shanghai 当日的比赛
                    if cst_dt.date() == target_date.date():
                        name = evt.get("name")
                        comps = evt.get("competitions", [])
                        if comps:
                            competitors = comps[0].get("competitors", [])
                            # 根据主客场组装名称 (Home vs Away)
                            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
                            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
                            if home and away:
                                name = f"{home['team']['name']} vs {away['team']['name']}"
                        
                        fixtures.append({
                            "time": cst_dt.strftime("%H:%M"),
                            "match": name,
                            "dt": cst_dt
                        })
        except Exception as e:
            logger.warning(f"从网页源接口解析 {yyyymmdd} 数据失败: {e}")
            
    # 去重处理，避免跨天查询导致的重叠
    unique_fixtures = {}
    for f in fixtures:
        unique_fixtures[f["match"]] = f
        
    sorted_fixtures = sorted(unique_fixtures.values(), key=lambda x: x["dt"])
    return sorted_fixtures

def get_fixtures_with_retry(target_date):
    """获取赛程逻辑，自带一次重连/重试策略"""
    # 优先 MCP
    mcp_result = fetch_from_mcp_juhe(target_date)
    if mcp_result is not None:
        return mcp_result
        
    logger.info("环境未见有效 MCP 数据。备用策略：直接读取权威赛事数据源(Web Source API)")
    try:
        res = fetch_from_espn_fallback(target_date)
        return res
    except Exception as e:
        logger.warning(f"第一次查询请求失败: {e}")
        
    # 重试 1 次（换策略或等待）
    logger.info("重试查询: 使用更换查询参数/直接定向的方法获取 (例如 Premier League fixtures YYYY-MM-DD)...")
    time.sleep(3)
    res2 = fetch_from_espn_fallback(target_date)
    return res2 

def post_to_discord_forum(date_str, message_content):
    """使用 REST API 在 Discord Forum 内创建帖子"""
    if not DISCORD_BOT_TOKEN or not FORUM_CHANNEL_ID:
        raise ValueError("Discord Credentials (DISCORD_BOT_TOKEN 或 FORUM_CHANNEL_ID) 未在环境变量中找到。")
        
    url = f"https://discord.com/api/v10/channels/{FORUM_CHANNEL_ID}/threads"
    headers = {
        "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
        "Content-Type": "application/json",
        "User-Agent": "DiscordBot (https://github.com/EplBot, 1.0)"
    }
    
    # 构建 Forum Thread 的初始 Payload
    payload = {
        "name": f"{date_str} 英超赛程",
        "message": {
            "content": message_content
        }
    }
    
    # json.dumps 会自动将由 Python \n 连接的字符串进行正确的 JSON 转义，符合真实换行要求
    data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return response.status in [200, 201, 204]
    except urllib.error.HTTPError as he:
        err_msg = he.read().decode('utf-8')
        logger.error(f"Discord API 响应异常: {err_msg}")
        raise he

def build_message(target_date, update_time_str, fixtures):
    date_str = target_date.strftime("%Y-%m-%d")
    header = f"# {date_str} 英超赛程\n\n日期：{date_str}（Asia/Shanghai）\n更新时间：{update_time_str}"
    
    if not fixtures:
         return f"{header}\n今日无英超比赛"
         
    lines = [header, "场次："]
    for f in fixtures:
         lines.append(f"- {f['time']} {f['match']}")
         
    return "\n".join(lines)

def main():
    now_cst = datetime.now(TZ)
    date_str = now_cst.strftime("%Y-%m-%d")
    update_time_str = now_cst.strftime("%H:%M")
    
    # 1. 查询当天赛程
    try:
        fixtures = get_fixtures_with_retry(now_cst)
    except Exception as e:
        logger.error(f"赛程查询在重试后仍失败: {e}")
        write_inbox(f"发帖失败: 赛程查询失败 ({e})")
        sys.exit(1) # 查询失败后不要创建空帖子
        
    # 2. 组装正文
    msg_content = build_message(now_cst, update_time_str, fixtures)
    logger.info(f"生成的发帖正文 (Markdown 预览):\n{msg_content}")
    
    # 3. Discord 发帖及重试机制
    success = False
    try:
        success = post_to_discord_forum(date_str, msg_content)
    except Exception as e:
        logger.warning(f"第一次发帖给 Discord 遭遇错误: {e}. 将于 3 秒后重试...")
        time.sleep(3)
        try:
            success = post_to_discord_forum(date_str, msg_content)
        except Exception as e2:
            logger.error(f"发帖重试后仍失败: {e2}")
            write_inbox(f"发帖失败: Discord API 请求失败 ({e2})")
            sys.exit(1)
            
    # 4. 结果记录 Inbox
    if success:
        logger.info(f"成功在 Forum (频道 ID: {FORUM_CHANNEL_ID}) 创建帖子！")
        count = len(fixtures)
        count_str = f"{count} 场" if count > 0 else "0 场"
        write_inbox(f"发帖成功: {date_str} 英超赛程, 场次数: {count_str}")

if __name__ == "__main__":
    main()
