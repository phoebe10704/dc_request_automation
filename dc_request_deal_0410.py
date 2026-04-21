import asyncio
import json
import logging
import os
import re
from collections import Counter
from datetime import datetime

import requests
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright


# =========================
# 配置区（请按环境修改）
# =========================

LOG_DIR = os.path.abspath(".")
LOG_FILE = os.path.join(LOG_DIR, "dc_request_deal.log")
logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

# Playwright 可选：指定本机 Chrome 路径；不存在则走默认浏览器
CHROME_PATH = os.environ.get("CHROME_PATH", r"C:\Program Files\Google\Chrome\Application\chrome.exe")

# ITSM
ITSM_LIST_URL = "http://21.104.121.123:8080/opmanager-itsm-order/srmInfo/third-party/list"
ITSM_AUTH = "*"

# CMDB
CMDB_URL = "http://collect.cmdb.eprod-kzxl.cnqb/v2/es/physical_machine"
CMDB_AUTH = "*"

# 云新/DCM
DCM_BASE = "http://oobs.eprod-kzxl.cncb:8080"
DCM_TOKEN = "*"

# 已存在：云新查询设备信息接口
DCM_GET_DEVICE_INFO_URL = f"{DCM_BASE}/ws/restful/dcm/asset/getdeviceinfo"

# TODO: 这里替换成真实方法名（文档中的 ****）
DCM_DEVICE_IMPORT_URL = f"{DCM_BASE}/ws/restful/dcm/****"  # 设备资产导入接口（field2 覆盖；field11 为云新存量单号+本单 order_id 拼接后整串覆盖）

# 企业微信机器人
ROBOT_URL = "http://robot.gw.sec.eprod-kzxl.cncb/newmedia-ewechat-api/wechat-group-robot/send"
ROBOT_GROUP_ID = "1803"
ROBOT_MENTION_LIST = ["123", "456"]  # 按需替换

# B 流程备注与「走 B」判定：设备状态命中以下任一值视为受限（可按业务调整）
RESTRICTED_DEVICE_STATUSES = ["生产", "开发测试", "职场办公", "下架在途", "回收待报废"]

# 转派备注前缀：与人工填写区分，表明为脚本自动处理（可按需改文案）
AUTOMATION_REMARK_PREFIX = "【系统自动处理】"


# =========================
# 通用工具
# =========================

def log_order_step(order_id: str, step: str, **kwargs):
    extra = f" | {json.dumps(kwargs, ensure_ascii=False)}" if kwargs else ""
    logging.info(f"[ORDER:{order_id}] {step}{extra}")


def robot_alt(notice: str):
    """
    发送通知到企业微信群机器人
    """
    headers = {"Content-Type": "application/json;charset=UTF-8"}
    data = {
        "groupId": ROBOT_GROUP_ID,
        "reqData": {
            "msgtype": "text",
            "ewechatMsg": {
                "content": notice,
                "mentionedMobileList": ROBOT_MENTION_LIST,
            },
        },
    }
    try:
        resp = requests.post(ROBOT_URL, json=data, headers=headers, timeout=10)
        resp.raise_for_status()
        logging.info(f"[NOTIFY] 企业微信通知发送成功: {resp.text}")
        return True
    except requests.exceptions.RequestException as e:
        logging.error(f"[NOTIFY] 企业微信通知发送失败: {e}")
        return False


# =========================
# ITSM / CMDB 数据获取
# =========================

def get_itsm_info():
    """
    获取待处理 ITSM 工单，并抽取 device_info_list
    """
    headers = {"Authorization": ITSM_AUTH}
    params = {"serviceKeys": "ITSM_RESOURCE_APPLY", "status": "1002"}

    try:
        result = requests.get(url=ITSM_LIST_URL, params=params, headers=headers, timeout=15).json()
    except Exception as e:
        logging.error(f"[BATCH] 获取 ITSM 工单失败: {e}")
        return []

    resource_list = []
    for item in result.get("data", []):
        order_id = item.get("no")
        try:
            service_name = item.get("serviceName")
            status_name = item.get("statusName")
            current_handler = item.get("currentHandlerUserRealName")

            if service_name == "资源管理类>资源申请" and status_name == "实施中" and current_handler == "狄稳(diwen_kzx)":
                ext_table_fields = item.get("extTableFields") or {}

                device_info_list = []
                seen_sns = set()
                for device in ext_table_fields.get("deviceInfo", []) or []:
                    sn = device.get("sn")
                    if sn in seen_sns:
                        continue
                    extracted = {"sn": sn}
                    if "hostname" in device:
                        extracted["hostname"] = device.get("hostname")
                    if "manageIp" in device:
                        extracted["manageIp"] = device.get("manageIp")
                    device_info_list.append(extracted)
                    seen_sns.add(sn)

                resource_list.append(
                    {
                        "order_id": order_id,
                        "device_info_list": device_info_list,
                        "current_handler": current_handler,
                    }
                )
        except Exception as e:
            logging.error(f"[ORDER:{order_id}] 解析 ITSM 工单异常: {e}")
            continue

    logging.info(f"[BATCH] ITSM 待处理工单数: {len(resource_list)}")
    return resource_list


def _extract_status_string(store_device_status):
    if store_device_status is None:
        return ""
    if isinstance(store_device_status, str):
        return store_device_status.strip()
    if isinstance(store_device_status, dict):
        for k in ("name", "value", "status"):
            v = store_device_status.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    return str(store_device_status).strip()


def query_single_device_info(sn: str) -> dict:
    """
    查询 CMDB 设备状态与设备类型
    """
    headers = {"Content-Type": "application/json;charset=UTF-8", "Authorization": CMDB_AUTH}
    payload = {
        "fields": ["store_device_status", "device_name", "ip", "hostname"],
        "param": {"sn": sn},
        "pagesize": 10,
        "page": 1,
    }

    try:
        resp = requests.post(CMDB_URL, json=payload, headers=headers, timeout=15)
        if resp.status_code != 200:
            logging.error(f"[CMDB] sn={sn} 请求失败，状态码={resp.status_code}")
            return {"device_status": "", "device_type": ""}

        data = resp.json()
        for item in data.get("data", {}).get("data", []):
            source = item.get("_source", {}) or {}
            status = _extract_status_string(source.get("store_device_status"))
            device_type = source.get("device_name") or ""
            logging.info(f"[CMDB] sn={sn} 状态={status}, 设备类型={device_type}")
            return {"device_status": status, "device_type": str(device_type).strip()}

        return {"device_status": "", "device_type": ""}
    except Exception as e:
        logging.error(f"[CMDB] sn={sn} 查询异常: {e}")
        return {"device_status": "", "device_type": ""}


def get_devices_info(device_info_list):
    """
    给设备信息补齐 device_status 和 device_type
    """
    updated = []
    for device in device_info_list or []:
        sn = device.get("sn")
        if sn:
            d = device.copy()
            cmdb_info = query_single_device_info(sn)
            d["device_status"] = cmdb_info.get("device_status", "")
            d["device_type"] = cmdb_info.get("device_type", "")
            if not d["device_status"] or not d["device_type"]:
                logging.warning(
                    f"[CMDB] sn={sn} 信息不完整: device_status={d['device_status']}, device_type={d['device_type']}"
                )
            updated.append(d)
        else:
            updated.append(device)
    return updated


# =========================
# 云新/DCM 接口
# =========================

# 上架单号在云新 field11 等字段中的文本形态（与逗号/顿号等分隔符无关，解析时整段匹配）
SHELVING_ORDER_ID_PATTERN = re.compile(r"REQU\S*")


def _fetch_dcm_device_list(sn: str) -> list:
    """云新 getdeviceinfo，返回 deviceList。"""
    headers = {"Content-Type": "application/json;charset=UTF-8"}
    payload = {"sn": sn, "token": DCM_TOKEN}
    try:
        resp = requests.post(DCM_GET_DEVICE_INFO_URL, json=payload, headers=headers, timeout=15)
        if resp.status_code != 200:
            logging.error(f"[DCM] getdeviceinfo 失败 sn={sn}, status={resp.status_code}")
            return []

        data = resp.json()
        if data.get("statuscode") != 0:
            logging.warning(f"[DCM] getdeviceinfo 业务异常 sn={sn}, msg={data.get('message')}")
            return []

        device_list = data.get("deviceList", []) or []
        if not device_list:
            logging.info(f"[DCM] sn={sn} 未找到设备")
        return device_list
    except Exception as e:
        logging.error(f"[DCM] getdeviceinfo 异常 sn={sn}: {e}")
        return []


def query_field11_shelving_order_ids(sn: str) -> list:
    """
    仅从云新 baseInfo.field11 字符串中解析上架单号（REQU...）。
    其他 field 中可能含下架单、到货单等 REQ 类单号，不得混入 field11 拼接逻辑。
    """
    device_list = _fetch_dcm_device_list(sn)
    if not device_list:
        return []

    orders = []
    for device in device_list:
        base_info = device.get("baseInfo", {}) or {}
        value = base_info.get("field11")
        if isinstance(value, str) and value:
            orders.extend(SHELVING_ORDER_ID_PATTERN.findall(value))

    unique_orders = sorted(set(orders))
    logging.info(f"[DCM] sn={sn} field11 上架单号={unique_orders}")
    return unique_orders


# 写入 field11 时，多个上架单号之间的拼接符（云新习惯多为英文逗号；若现场用顿号可改为 "、"）
FIELD11_SHELVING_ORDER_SEP = ","


def build_field11_shelving_orders(sn: str, order_id) -> str:
    """
    仅从 field11 解析出的上架单号（存量），再追加本次 order_id（若尚未出现），
    拼接成写入 field11 的整串（覆盖更新但内容含存量+增量）。
    存量解析用正则提取 REQU…，与 field11 内原先用逗号或顿号分隔无关。
    """
    existing = query_field11_shelving_order_ids(sn)
    oid = str(order_id).strip()
    seen = set(existing)
    parts = list(existing)
    if oid not in seen:
        parts.append(oid)
    return FIELD11_SHELVING_ORDER_SEP.join(parts)


def update_device_status_and_append_shelving_order(order_id: str, device_info_list: list):
    """
    同步云新：
    1) 设备资产导入：baseInfo 的 field2 覆盖为「上线在途」；
    2) 设备资产导入：baseInfo 的 field11 为「云新存量上架单号 + 本次 order_id」去重后拼接的整串覆盖写入。
       必填：servicetag、type。
    """
    headers = {"Content-Type": "application/json;charset=UTF-8"}
    summary = {
        "total": len(device_info_list or []),
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "failed_sns": [],
        "skipped_sns": [],
    }

    for device in device_info_list or []:
        sn = device.get("sn")
        device_type = (device.get("device_type") or "").strip()
        if not device_type:
            logging.error(f"[ORDER:{order_id}] 同步云新时缺失 device_type(CMDB)，无法导入，sn={sn}")
            summary["skipped"] += 1
            summary["skipped_sns"].append(sn)
            continue

        field11_value = build_field11_shelving_orders(sn, order_id)
        # 导入接口：field2 覆盖；field11 为存量+本单拼接整串覆盖
        import_payload = {
            "token": DCM_TOKEN,
            "deviceList": [
                {
                    "baseInfo": {
                        "servicetag": sn,
                        "type": device_type,
                        "field2": "上线在途",
                        "field11": field11_value,
                    }
                }
            ],
        }
        try:
            resp = requests.post(DCM_DEVICE_IMPORT_URL, json=import_payload, headers=headers, timeout=15)
            resp.raise_for_status()
            data = resp.json()
            if data.get("statuscode") != 0:
                logging.error(f"[ORDER:{order_id}] 资产导入失败 sn={sn}: {data}")
                summary["failed"] += 1
                summary["failed_sns"].append(sn)
            else:
                logging.info(
                    f"[ORDER:{order_id}] 资产导入成功 sn={sn}, "
                    f"field2 已覆盖为上线在途，field11 已覆盖写入（存量+本单拼接）={field11_value}"
                )
                summary["success"] += 1
        except Exception as e:
            logging.error(f"[ORDER:{order_id}] 资产导入请求异常 sn={sn}: {e}")
            summary["failed"] += 1
            summary["failed_sns"].append(sn)

    summary["all_synced"] = summary["total"] > 0 and summary["failed"] == 0 and summary["skipped"] == 0
    logging.info(f"[ORDER:{order_id}] 云新资产导入流程结束 | {json.dumps(summary, ensure_ascii=False)}")
    return summary


# =========================
# Web 自动化
# =========================

async def _launch_browser():
    p = await async_playwright().start()
    launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
    if CHROME_PATH and os.path.exists(CHROME_PATH):
        launch_kwargs["executable_path"] = CHROME_PATH
    browser = await p.chromium.launch(**launch_kwargs)
    context = await browser.new_context()
    page = await context.new_page()
    page.set_default_timeout(60000)
    page.set_default_navigation_timeout(60000)
    return p, browser, context, page


async def perform_web_automation_A(order_id):
    """
    type A 的 Web 页面自动化
    """
    log_order_step(order_id, "A流程开始")
    p = browser = context = None
    try:
        p, browser, context, page = await _launch_browser()

        await page.goto("http://28.104.111.42:8088/v2/home")
        await page.locator("#phone_pw").fill("")
        await page.locator("#pw").fill("")
        login_btn = page.locator("//button[@class='login-btn']")
        await login_btn.first.wait_for(state="visible")
        await login_btn.first.click()
        await page.wait_for_timeout(2000)

        detail_url = f"http://28.104.111.42:8088/v2/serverAbout/serviceDetail/{order_id}-0"
        await page.goto(detail_url)
        await page.wait_for_timeout(2000)

        transfer_btn = page.get_by_role("button", name="转派")
        await transfer_btn.first.wait_for(state="visible")
        await transfer_btn.first.click()
        await page.wait_for_timeout(1000)

        handler_input = page.locator(
            "div.el-dialog__wrapper:not([style*='display: none']) input.el-input__inner[placeholder='请输入姓名']"
        )
        await handler_input.first.wait_for(state="visible")
        await handler_input.first.click()
        await handler_input.fill("陈征岳")
        await page.locator("//li[./span[text()='陈征岳(chenzhengyue_kzx)']]").click()

        await page.locator("//textarea[@placeholder='请输入备注信息']").fill(
            f"{AUTOMATION_REMARK_PREFIX}\n请分配机柜"
        )
        confirm_btn = page.get_by_role("button", name="确定")
        await confirm_btn.first.wait_for(state="visible")
        await confirm_btn.first.click()

        log_order_step(order_id, "A流程完成", result="success")
        return True
    except PlaywrightTimeoutError as e:
        log_order_step(order_id, "A流程超时失败", error=str(e))
        return False
    except Exception as e:
        log_order_step(order_id, "A流程异常失败", error=str(e))
        return False
    finally:
        if context:
            await context.close()
        if browser:
            await browser.close()
        if p:
            await p.stop()


async def perform_web_automation_B(
    order_id, device_info_list, *, online_transit_field11_mismatch: bool = False
):
    """
    type B 的 Web 页面自动化；默认备注中仅列出命中 RESTRICTED_DEVICE_STATUSES 的设备（序列号 + 状态）。
    当 online_transit_field11_mismatch 为 True 且无受限设备明细时，使用「上线在途 + field11 未含本单」专用说明并列出相关 SN。
    """
    log_order_step(order_id, "B流程开始")
    parts = []
    for device in device_info_list or []:
        status = device.get("device_status", "")
        if status not in RESTRICTED_DEVICE_STATUSES:
            continue
        parts.append(f"设备序列号: {device.get('sn', '')}, 设备现有状态: {status}; ")
    device_info_str = "".join(parts)

    if online_transit_field11_mismatch and not device_info_str.strip():
        online_sns = [
            d.get("sn", "")
            for d in (device_info_list or [])
            if d.get("device_status", "") == "上线在途"
        ]
        online_sns = [s for s in online_sns if s]
        sn_block = "\n".join(f"- {s}" for s in online_sns) if online_sns else "- (无序列号)"
        remark_text = (
            f"{AUTOMATION_REMARK_PREFIX}\n"
            "本工单中存在状态为「上线在途」的设备，且云新 field11 上架单号中未包含本单号，"
            "表示该等设备可能已被其他申请流程占用，当前状态仍为上线在途，请核对并调整。"
            "相关设备序列号如下：\n"
            f"{sn_block}"
        )
    else:
        remark_text = (
            f"{AUTOMATION_REMARK_PREFIX}\n"
            "只允许当前状态为'新购待使用/回收待使用'的设备才可以被申请使用。"
            "该批申请的设备存在资源使用冲突情况，详情如下，请重新调整申请的设备: \n"
            f"{device_info_str}"
        )

    p = browser = context = None
    try:
        p, browser, context, page = await _launch_browser()

        await page.goto("http://28.104.111.42:8088/v2/home")
        await page.locator("#phone_pw").fill("")
        await page.locator("#pw").fill("")
        login_btn = page.locator("//button[@class='login-btn']")
        await login_btn.first.wait_for(state="visible")
        await login_btn.first.click()
        await page.wait_for_timeout(2000)

        detail_url = f"http://28.104.111.42:8088/v2/serverAbout/serviceDetail/{order_id}-0"
        await page.goto(detail_url)
        await page.wait_for_timeout(2000)

        transfer_btn = page.get_by_role("button", name="转派")
        await transfer_btn.first.wait_for(state="visible")
        await transfer_btn.first.click()
        await page.wait_for_timeout(1000)

        handler_input = page.locator(
            "div.el-dialog__wrapper:not([style*='display: none']) input.el-input__inner[placeholder='请输入姓名']"
        )
        await handler_input.first.wait_for(state="visible")
        await handler_input.first.click()
        await handler_input.fill("方沅生")
        await page.locator("//li[./span[text()='方沅生(fangyuansheng_kzx)']]").click()

        await page.locator("//textarea[@placeholder='请输入备注信息']").fill(remark_text)

        confirm_btn = page.get_by_role("button", name="确定")
        await confirm_btn.first.wait_for(state="visible")
        await confirm_btn.first.click()

        log_order_step(order_id, "B流程完成", result="success")
        return True
    except PlaywrightTimeoutError as e:
        log_order_step(order_id, "B流程超时失败", error=str(e))
        return False
    except Exception as e:
        log_order_step(order_id, "B流程异常失败", error=str(e))
        return False
    finally:
        if context:
            await context.close()
        if browser:
            await browser.close()
        if p:
            await p.stop()


# =========================
# 业务决策
# =========================

async def process_order_device_statuses(order_data):
    """
    根据设备状态决定走 A 或 B。
    存在「上线在途」设备时：按 SN 查云新 field11 中的上架单号，须每一台都包含本单 order_id 才可能走 A；
    只要有一台未包含本单号，整单走 B。
    走 A 且成功后，调用新函数同步：
      - field2：通过 DCM 导入接口覆盖为“上线在途”
      - field11：云新 query 存量上架单号 + 本单 order_id 拼接后整串覆盖
    """
    order_id = order_data.get("order_id")
    device_info_list = order_data.get("device_info_list") or []
    order_id_str = str(order_id).strip()

    log_order_step(order_id, "工单处理开始", device_count=len(device_info_list))

    # 分离“上线在途”与其它设备
    online_in_transit_devices = []
    other_devices = []
    for device in device_info_list:
        if device.get("device_status", "") == "上线在途":
            online_in_transit_devices.append(device)
        else:
            other_devices.append(device)

    log_order_step(
        order_id,
        "设备状态分组完成",
        online_in_transit_count=len(online_in_transit_devices),
        other_count=len(other_devices),
    )

    # 特殊逻辑：存在“上线在途”设备——以每台 SN 查云新 field11 中的上架单号：
    # 只要有一台未包含本单 order_id，整单走 B；仅当全部 SN 的 field11 都包含本单号时才可走后续 A 分支。
    if online_in_transit_devices:
        all_online_linked_this_order = True
        for online_device in online_in_transit_devices:
            sn = online_device.get("sn")
            field11_order_ids = query_field11_shelving_order_ids(sn)
            log_order_step(order_id, "查询云新 field11 上架单号", sn=sn, field11_order_ids=field11_order_ids)
            if order_id_str not in field11_order_ids:
                all_online_linked_this_order = False

        if all_online_linked_this_order:
            allowed_statuses = ["新购待使用", "回收待使用"]
            all_other_devices_valid = all(
                d.get("device_status", "") in allowed_statuses for d in other_devices
            )
            if all_other_devices_valid:
                ok = await perform_web_automation_A(order_id)
                if ok:
                    sync_summary = update_device_status_and_append_shelving_order(
                        order_id=str(order_id),
                        device_info_list=device_info_list,
                    )
                    if not sync_summary.get("all_synced"):
                        reason = (
                            f"A流程成功但云新同步不完整: "
                            f"success={sync_summary.get('success', 0)}, "
                            f"failed={sync_summary.get('failed', 0)}, "
                            f"skipped={sync_summary.get('skipped', 0)}"
                        )
                        log_order_step(order_id, "A后置同步失败", reason=reason, sync_summary=sync_summary)
                        return {"order_id": order_id, "status": "failed", "action": "A", "reason": reason}
                    return {"order_id": order_id, "status": "success", "action": "A", "reason": ""}
                return {"order_id": order_id, "status": "failed", "action": "A", "reason": "A流程执行失败"}
            ok = await perform_web_automation_B(order_id, device_info_list)
            return {
                "order_id": order_id,
                "status": "success" if ok else "failed",
                "action": "B",
                "reason": "" if ok else "B流程执行失败",
            }

        ok = await perform_web_automation_B(
            order_id, device_info_list, online_transit_field11_mismatch=True
        )
        return {
            "order_id": order_id,
            "status": "success" if ok else "failed",
            "action": "B",
            "reason": "" if ok else "B流程执行失败",
        }

    # 常规逻辑：无“上线在途”设备（不查云新 field11 上架单号）
    device_statuses = [d.get("device_status", "") for d in device_info_list]
    allowed_for_a = ["新购待使用", "回收待使用"]
    all_in_allowed_for_a = all(status in allowed_for_a for status in device_statuses)
    log_order_step(order_id, "常规规则评估", device_statuses=device_statuses, all_in_allowed_for_a=all_in_allowed_for_a)

    if all_in_allowed_for_a:
        ok = await perform_web_automation_A(order_id)
        if ok:
            sync_summary = update_device_status_and_append_shelving_order(
                order_id=str(order_id),
                device_info_list=device_info_list,
            )
            if not sync_summary.get("all_synced"):
                reason = (
                    f"A流程成功但云新同步不完整: "
                    f"success={sync_summary.get('success', 0)}, "
                    f"failed={sync_summary.get('failed', 0)}, "
                    f"skipped={sync_summary.get('skipped', 0)}"
                )
                log_order_step(order_id, "A流程成功单云新同步失败", reason=reason, sync_summary=sync_summary)
                return {"order_id": order_id, "status": "failed", "action": "A", "reason": reason}
            return {"order_id": order_id, "status": "success", "action": "A", "reason": ""}
        return {"order_id": order_id, "status": "failed", "action": "A", "reason": "A流程执行失败"}

    has_restricted_status = any(status in RESTRICTED_DEVICE_STATUSES for status in device_statuses)
    log_order_step(
        order_id,
        "受限设备状态评估",
        restricted_statuses=RESTRICTED_DEVICE_STATUSES,
        has_restricted_status=has_restricted_status,
    )
    if has_restricted_status:
        ok = await perform_web_automation_B(order_id, device_info_list)
        return {
            "order_id": order_id,
            "status": "success" if ok else "failed",
            "action": "B",
            "reason": "" if ok else "B流程执行失败",
        }

    # 没匹配到 A/B 的兜底
    reason = f"设备状态未匹配既定规则: {device_statuses}"
    log_order_step(order_id, "规则未命中", reason=reason)
    return {"order_id": order_id, "status": "failed", "action": "NONE", "reason": reason}


# =========================
# 单批次执行（适配 crontab）
# =========================

async def run_one_batch():
    started_at = datetime.now()
    logging.info(f"[BATCH] 开始执行，time={started_at}")

    resource_list = get_itsm_info()

    updated_resource_list = []
    for resource in resource_list:
        order_id = resource.get("order_id")
        device_info_list = resource.get("device_info_list", [])
        updated_device_info_list = get_devices_info(device_info_list)

        updated_resource = resource.copy()
        updated_resource["device_info_list"] = updated_device_info_list
        updated_resource_list.append(updated_resource)

        log_order_step(order_id, "设备状态查询完成", device_count=len(updated_device_info_list))

    results = []
    for order_data in updated_resource_list:
        order_id = order_data.get("order_id")
        try:
            result = await process_order_device_statuses(order_data)
        except Exception as e:
            logging.exception(f"[ORDER:{order_id}] 处理工单异常")
            result = {"order_id": order_id, "status": "failed", "action": "NONE", "reason": f"未捕获异常: {e}"}
        results.append(result)

    total = len(results)
    by_status = Counter(r["status"] for r in results)
    by_action = Counter(r["action"] for r in results)
    failed_orders = [r for r in results if r["status"] == "failed"]
    processed_order_ids = [str(r.get("order_id", "")).strip() for r in results if str(r.get("order_id", "")).strip()]

    ended_at = datetime.now()
    duration_s = int((ended_at - started_at).total_seconds())

    summary_lines = [
        "【DC工单自动化批次总结】",
        f"开始时间: {started_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"结束时间: {ended_at.strftime('%Y-%m-%d %H:%M:%S')}",
        f"耗时: {duration_s}s",
        f"总工单数: {total}",
        f"处理工单order_id列表: {', '.join(processed_order_ids) if processed_order_ids else '(空)'}",
        f"成功: {by_status.get('success', 0)}",
        f"失败: {by_status.get('failed', 0)}",
        f"A流程处理数: {by_action.get('A', 0)}",
        f"B流程处理数: {by_action.get('B', 0)}",
    ]

    if failed_orders:
        summary_lines.append("失败明细(最多10条):")
        summary_lines.extend([f"- {r['order_id']}: {r['reason']}" for r in failed_orders[:10]])

    summary_text = "\n".join(summary_lines)
    logging.info(f"[BATCH] 批次结束汇总:\n{summary_text}")
    robot_alt(summary_text)


if __name__ == "__main__":
    asyncio.run(run_one_batch())