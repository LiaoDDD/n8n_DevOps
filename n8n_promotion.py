#!/usr/bin/env python3
"""
n8n 自動上版（preview -> prod）

只做你目前完全理解的那套流程：
1. 在 preview 找 workflow 名稱 -> ID
2. 匯出 workflow JSON
3. 從 JSON 找 credentials ID -> 匯出 credentials JSON
4. 在 prod 匯入 credentials + workflow
5. 在 prod 啟用該 workflow
6. 重啟 prod 容器（可選）

所有關鍵地方都用 STEP 註解對應到你手動做過的步驟。
"""

import argparse
import json
import subprocess
import sys
from typing import List, Optional, Set


# ---------- 共用小工具 ----------

def run(cmd: List[str], capture: bool = True, check: bool = True) -> str:
    """
    執行系統指令的小工具，包一層方便之後呼叫。

    :param cmd: 例如 ["docker", "ps"]
    :param capture: 是否要接收 stdout
    :param check: 是否在非 0 return code 時直接退出
    """
    # print(f"[DEBUG] run: {' '.join(cmd)}")  # 若要除錯可打開
    if capture:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True
        )
        if check and result.returncode != 0:
            print(f"指令失敗：{' '.join(cmd)}", file=sys.stderr)
            print(result.stderr, file=sys.stderr)
            sys.exit(result.returncode)
        return result.stdout.strip()
    else:
        result = subprocess.run(cmd)
        if check and result.returncode != 0:
            print(f"指令失敗：{' '.join(cmd)}", file=sys.stderr)
            sys.exit(result.returncode)
        return ""


def docker_exec(container: str, command: str, capture: bool = True) -> str:
    """
    在指定 container 裡執行一段 shell 指令，等同於：

    docker exec -i <container> sh -lc "<command>"
    """
    return run(["docker", "exec", "-i", container, "sh", "-lc", command],
               capture=capture)


def find_workflow_id_by_name(container: str,
                             workflow_name: str) -> Optional[str]:
    """"
    1. 先試用 --rawOutput (TSV)
    2. 沒找到再用一般輸出 fallback
    """
    # 1) 嘗試 TSV 格式
    output = docker_exec(
        container,
        "n8n list:workflow --rawOutput 2>/dev/null || true"
    )

    wf_id = None
    if output:
        for line in output.splitlines():
            parts = line.split("\t")
            # parts[0] = ID, parts[1] = Name (大部分版本是這樣)
            if len(parts) >= 2 and parts[1] == workflow_name:
                wf_id = parts[0]
                break

    # 2) 若沒找到，用一般輸出做備援
    if not wf_id:
        output = docker_exec(container, "n8n list:workflow || true")
        for line in output.splitlines():
            if workflow_name in line:
                # 先試用 | 分隔
                if "|" in line:
                    parts = line.split("|")
                    # 0: ID, 1: 名稱, 2: active
                    if len(parts) >= 2 and parts[1] == workflow_name:
                        wf_id = parts[0].strip()
                        break
                else:
                    # 再退回舊邏輯：用空白切
                    wf_id = line.split()[0].strip()
                    break

    return wf_id


def parse_credential_ids_from_workflow_json(raw_json: str) -> Set[str]:
    """
    STEP 5 對應：
    手動時你會「cat 測試.json」然後自己找 "credentials": { ... "id": "xxx" }

    這裡用程式幫你從 JSON 裡找出所有 credentials.id。
    """
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as e:
        print("無法解析 workflow JSON：", e, file=sys.stderr)
        sys.exit(1)

    cred_ids: Set[str] = set()

    def extract_nodes(obj):
        if isinstance(obj, dict) and "nodes" in obj:
            return obj["nodes"]
        return None

    nodes = None
    # 有些版本 export:workflow 回傳 list，有些是單一物件
    if isinstance(data, list):
        for wf in data:
            nodes = extract_nodes(wf)
            if nodes:
                break
    else:
        nodes = extract_nodes(data)

    if not nodes:
        print("在 workflow JSON 中找不到 nodes，格式可能與預期不同。",
              file=sys.stderr)
        return cred_ids

    for node in nodes:
        if not isinstance(node, dict):
            continue
        creds = node.get("credentials")
        if not isinstance(creds, dict):
            continue
        for c in creds.values():
            if isinstance(c, dict):
                cid = c.get("id")
                if cid:
                    cred_ids.add(cid)

    return cred_ids


# ---------- 主流程 ----------

def main():
    parser = argparse.ArgumentParser(
        description="：以 workflow 名稱自動從 preview 推到 prod"
    )
    parser.add_argument("workflow_name", help="要上板的 n8n workflow 名稱")
    parser.add_argument("--preview-container", default="n8n-prod",
                        help="preview 環境 container 名稱（預設:n8n-prod）")
    parser.add_argument("--prod-container", default="n8n-prod-prod",
                        help="prod 環境 container 名稱（預設:n8n-prod-prod）")
    parser.add_argument("--export-dir", default="/data/export",
                        help="兩個 container 共用的 export 路徑（預設: /data/export）")
    parser.add_argument("--no-decrypt", action="store_true",
                        help="匯出 credentials 時不要加 --decrypted")
    parser.add_argument("--no-restart", action="store_true",
                        help="最後不要重啟 prod container")
    parser.add_argument("--no-activate", action="store_true",
                        help="只匯入，不啟用 workflow")

    args = parser.parse_args()

    wf_name = args.workflow_name
    preview = args.preview_container
    prod = args.prod_container
    export_dir = args.export_dir
    decrypt_creds = not args.no_decrypt
    do_restart = not args.no_restart
    do_activate = not args.no_activate

    wf_file = f"{wf_name}.json"         # STEP 4：匯出的 workflow JSON 檔名
    creds_file = f"{wf_name}_cre.json"  # STEP 6：匯出的 credentials JSON 檔名

    print("========================================")
    print(" n8n 自動上版 ")
    print("========================================")
    print(f"工作流名稱       : {wf_name}")
    print(f"Preview container: {preview}")
    print(f"Prod container   : {prod}")
    print(f"共用 export 目錄 : {export_dir}")
    print(f"匯出 credentials 解密(--decrypted): {decrypt_creds}")
    print(f"匯入後啟用 workflow               : {do_activate}")
    print(f"最後重啟 prod container           : {do_restart}")
    print("========================================")

    # ------------------------------------------------
    # STEP 3 (自動版)：在 preview 找出 workflow ID
    # 你手動時：n8n list:workflow 然後用眼睛找名稱
    # ------------------------------------------------
    print("==> [PREVIEW] 以名稱尋找 workflow ID ...")
    wf_id = find_workflow_id_by_name(preview, wf_name)
    if not wf_id:
        print(f"!! 在 {preview} 中找不到名稱為「{wf_name}」的 workflow。",
              file=sys.stderr)
        sys.exit(1)
    print(f"==> [PREVIEW] 發現 workflow ID = {wf_id}")

    # ------------------------------------------------
    # STEP 4 (自動版)：在 preview 匯出 workflow JSON
    # 手動對應：cd /data/export && n8n export:workflow --id=ID --output="測試.json"
    # ------------------------------------------------
    print(f"==> [PREVIEW] 匯出 workflow → {export_dir}/{wf_file}")
    docker_exec(
        preview,
        f"cd {export_dir} && "
        f"n8n export:workflow --id={wf_id} --output='{wf_file}'"
    )

    # ------------------------------------------------
    # STEP 5 (自動版)：從 workflow JSON 解析出 credentials IDs
    # 手動對應：cat 測試.json 然後用眼睛找 "credentials" 裡面的 "id"
    # ------------------------------------------------
    print("==> [PREVIEW] 從 workflow JSON 解析 credentials IDs ...")
    raw_json = docker_exec(preview, f"cat {export_dir}/{wf_file}")
    cred_ids = parse_credential_ids_from_workflow_json(raw_json)

    # ------------------------------------------------
    # STEP 6 (自動版)：使用這些 credentials IDs 匯出 credentials JSON
    # 手動對應：
    #   n8n export:credentials --id=<IDs> --output="測試_cre.json" --decrypted
    # ------------------------------------------------
    if not cred_ids:
        print("==> [PREVIEW] 未解析到任何 credentials（此 workflow 可能不需憑證）。")
    else:
        # 排序只是讓輸出順序固定，方便閱讀
        cred_list = sorted(cred_ids)
        print(f"==> [PREVIEW] 解析到 credentials IDs: {', '.join(cred_list)}")
        decrypt_flag = "--decrypted" if decrypt_creds else ""

        # 對每個 credential ID 各匯出一個檔案
        for cid in cred_list:
            cred_file = f"{wf_name}_cred_{cid}.json"
            print(f"==> [PREVIEW] 匯出 credential {cid} → {export_dir}/{cred_file}")
            docker_exec(
                preview,
                f"cd {export_dir} && "
                f"n8n export:credentials --id={cid} "
                f"--output='{cred_file}' {decrypt_flag}"
            )

    # ------------------------------------------------
    # 下面開始是 prod 端的動作
    # 對應你手動的 STEP 7 ~ STEP 13
    # ------------------------------------------------

    # STEP 9 (自動版)：在 prod 匯入 credentials
    # 手動對應：n8n import:credentials --input="測試_cre.json"
    if cred_ids:
        cred_list = sorted(cred_ids)
        print("==> [PROD] 開始匯入 credentials ...")
        for cid in cred_list:
            cred_file = f"{wf_name}_cred_{cid}.json"
            print(f"==> [PROD] 匯入 credential {cid} ← {cred_file}")
            docker_exec(
                prod,
                f"cd {export_dir} && "
                f"n8n import:credentials --input='{cred_file}'"
            )
    else:
        print("==> [PROD] 無 credentials 需要匯入。")

    # STEP 10 (自動版)：在 prod 匯入 workflow
    # 手動對應：n8n import:workflow --input="測試.json"
    print(f"==> [PROD] 匯入 workflow 檔案 {wf_file}")
    docker_exec(
        prod,
        f"cd {export_dir} && "
        f"n8n import:workflow --input='{wf_file}'"
    )

    # STEP 11 (自動版)：在 prod 再次用名稱找 workflow ID
    # 因為匯入後的 ID 可能跟 preview 不一樣
    print("==> [PROD] 以名稱尋找匯入後的 workflow ID ...")
    prod_wf_id = find_workflow_id_by_name(prod, wf_name)
    if not prod_wf_id:
        print("!! [PROD] 匯入後找不到對應名稱的 workflow，請手動檢查。",
              file=sys.stderr)
    else:
        print(f"==> [PROD] 新的 workflow ID = {prod_wf_id}")

        # STEP 12 (自動版)：啟用 workflow
        # 手動對應：n8n update:workflow --id=<ID> --active=true
        if do_activate:
            print("==> [PROD] 啟用 workflow（active=true）")
            docker_exec(
                prod,
                f"n8n update:workflow --id='{prod_wf_id}' --active=true"
            )
        else:
            print("==> [PROD] 依設定這次不啟用 workflow (--no-activate)。")

    # STEP 13 (自動版)：重啟 prod 容器
    # 手動對應：docker restart n8n-prod
    if do_restart:
        print("==> 重啟 prod container ...")
        run(["docker", "restart", prod], capture=False)
    else:
        print("==> 依設定這次不重啟 prod container (--no-restart)。")

    print("========================================")
    print(f"完成 ✅ workflow「{wf_name}」已從 preview 推到 prod（依你的設定啟用/重啟）。")
    print("========================================")


if __name__ == "__main__":
    main()
