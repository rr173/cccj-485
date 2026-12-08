#!/usr/bin/env python3
"""餐费报销与结算的可复跑 HTTP 接口示例（仅中心进程 + 模拟银行回执）。

本脚本会：

  1. 拉起一个独立的 ``python -m petmeal central`` 进程（独立 SQLite 文件、
     可选 X-Central-Token），并通过既有接口准备一条“正量实喂”记录
     （站点 home_a、喂食日 2026-12-01 / 2026-12-08；随后把宠物改站到
     home_b，证明报销归属仍以实喂记录上的站点/日期为准）。
  2. 登记两张报销单、登记两笔带站点与日期范围限制的捐款，财务一次性核准。
  3. 演示**需要挪动未付资助才能成功的操作**：退回 D1 捐款的一部分后，
     全局覆盖校验把 C2 的未付分摊从 D1 重新分配到 D2，操作成功；
     多退（会导致 C1 无人可覆盖）整笔拒绝且无任何残留。
  4. 演示**部分到账后结清余款**：第一张付款指令只收到 4000 分流水并
     结案（部分付款），随后为尚欠 6000 分开新指令；结案回执与流水
     乱序送达（先回执后流水）也能正确结案。
  5. 演示编号重传/同号改内容冲突、结案后清单外流水拒收，以及最后用
     D1 剩余资金结清 C1——即使 D1 已被退回 10000 分，原承诺仍全额兑现。

所有金额单位均为整数分。脚本默认为每次运行创建全新的临时数据库目录，
因此可以反复执行；也可用 ``--workdir DIR`` 指定目录（该目录内的库
按 demo.py 同样的“一次演练一个目录”约定使用）。

用法：
    python3 demo_reimbursement.py
    python3 demo_reimbursement.py --workdir /tmp/reim-demo --port 8830
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOKEN = "reim-demo-token"


def free_port(start: int) -> int:
    port = start
    while port < start + 200:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                port += 1
    raise RuntimeError("no free port")


def wait_ready(url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url + "/healthz", timeout=1) as r:
                if r.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.15)
    raise RuntimeError(f"service did not start: {url}")


class Client:
    """极小的 JSON HTTP 客户端，返回 (status, payload)。"""

    def call(self, base: str, method: str, path: str, body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            base + path, data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read())
            except Exception:
                return exc.code, {"raw": exc.read().decode(errors="replace")}

    def ok(self, base, method, path, body=None, headers=None):
        status, payload = self.call(base, method, path, body, headers)
        assert status < 400, f"{method} {path} -> {status}: {payload}"
        return payload

    def error(self, base, method, path, body=None, headers=None, *, status=None,
              code=None):
        got_status, payload = self.call(base, method, path, body, headers)
        assert got_status >= 400, f"{method} {path}: expected error, got {got_status}: {payload}"
        if status is not None:
            assert got_status == status, f"expected HTTP {status}, got {got_status}: {payload}"
        if code is not None:
            assert payload.get("error") == code, f"expected error code {code}, got {payload}"
        return got_status, payload


def section(title: str) -> None:
    print()
    print("=" * 84)
    print(title)
    print("=" * 84)


def show(obj, label: str = "") -> None:
    if label:
        print(label)
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def plan_map(claim_view: dict) -> dict:
    return {(p["claim_id"], p["donation_id"]): p["amount_cents"]
            for p in claim_view["coverage_plan"]}


class ReimbursementDemo:
    def __init__(self, workdir: Path, port: int, token: str):
        self.workdir = workdir
        self.port = port
        self.token = token
        self.base = f"http://127.0.0.1:{port}"
        self.CT = {"X-Central-Token": token}
        self.client = Client()
        self.proc: subprocess.Popen | None = None
        self.ids: dict = {}

    # ------------------------------------------------------------- process
    def start(self) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env["PYTHONPATH"] = str(HERE)
        log = open(self.workdir / "central.reim-demo.log", "w")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "petmeal", "central",
             "--db", str(self.workdir / "central.db"),
             "--port", str(self.port), "--token", self.token],
            cwd=str(self.workdir), env=env, stdout=log, stderr=subprocess.STDOUT)
        wait_ready(self.base)
        print(f"central 已启动: {self.base}  数据库: {self.workdir / 'central.db'}")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    # ------------------------------------------------------------- seeding
    def seed_feeding_records(self) -> None:
        c, C, CT = self.client, self.base, self.CT
        section("1. 准备既有配餐数据：两家站点、目录、批次、宠物与正量实喂记录")
        c.ok(C, "POST", "/api/v1/stations",
             {"station_id": "home_a", "name": "阳光家庭照护站"}, CT)
        c.ok(C, "POST", "/api/v1/stations",
             {"station_id": "home_b", "name": "月亮家庭照护站"}, CT)
        c.ok(C, "POST", "/api/v1/catalog/imports",
             {"observations": [{"product_name": "ChickenCan",
                                "alias_term": "chicken formula",
                                "substance_name": "chicken"}]}, CT)
        c.ok(C, "POST", "/api/v1/catalog/imports/publish", {"note": "reim demo"}, CT)
        c.ok(C, "POST", "/api/v1/batches",
             {"batch_id": "CHK1", "food_name": "ChickenCan",
              "available_portions": 200, "kcal": 45, "protein": 5,
              "fat": 2, "calcium": 7}, CT)
        c.ok(C, "POST", "/api/v1/pets",
             {"pet_id": "pet_mu", "name": "沐沐", "species": "dog",
              "station_id": "home_a"}, CT)
        c.ok(C, "PUT", "/api/v1/pets/pet_mu/allergens", {"allergens": []}, CT)
        c.ok(C, "PUT", "/api/v1/pets/pet_mu/requirement",
             {"kcal_min": 100, "kcal_max": 200, "protein_min": 10, "protein_max": 20,
              "fat_min": 4, "fat_max": 10, "calcium_min": 10, "calcium_max": 30,
              "portion_min": 2, "portion_max": 5, "servings": 2,
              "source": "veterinarian"}, CT)

        records = {}
        for day, key in [("2026-12-01", "feed:mu:2026-12-01:breakfast"),
                         ("2026-12-08", "feed:mu:2026-12-08:breakfast")]:
            menu = c.ok(C, "POST", "/api/v1/menus",
                        {"pet_id": "pet_mu", "day": day, "auto_release": True,
                         "meals": ["breakfast", "dinner"]}, CT)
            assert menu["status"] == "released", menu
            pkgs = menu["receipt"]["packages"]
            breakfast = next(p for p in pkgs if p["meal"] == "breakfast")
            dinner = next(p for p in pkgs if p["meal"] == "dinner")
            c.ok(C, "POST", "/api/v1/dispatches",
                 {"package_ids": [breakfast["package_id"], dinner["package_id"]]}, CT)
            ev = c.ok(C, "POST", "/api/v1/feed-events",
                      {"station_id": "home_a", "event_key": key, "day": day,
                       "meal": "breakfast", "package_id": breakfast["package_id"],
                       "status": "fed", "consumed_portions": breakfast["portions"]}, CT)
            # 同天晚餐登记一条零量拒食记录，用于后面的“正量”校验反例。
            refused = c.ok(C, "POST", "/api/v1/feed-events",
                           {"station_id": "home_a",
                            "event_key": f"feed:mu:{day}:dinner-refused", "day": day,
                            "meal": "dinner", "package_id": dinner["package_id"],
                            "status": "refused", "consumed_portions": 0}, CT)
            records[day] = {"fed_event_id": ev["event_id"],
                            "refused_event_id": refused["event_id"],
                            "breakfast_pkg": breakfast["package_id"]}
            print(f"  实喂记录 {day}: fed_event={ev['event_id']} "
                  f"正量 {breakfast['portions']} 份；refused_event={refused['event_id']}")
        self.ids["records"] = records

        # 宠物后来改站到 home_b；报销归属必须仍按实喂记录上的 home_a。
        moved = c.ok(C, "PATCH", "/api/v1/pets/pet_mu",
                     {"station_id": "home_b"}, CT)
        print("  宠物改站:", moved, "（不影响已发生实喂记录的站点归属）")

    # ------------------------------------------------------------- scenario
    def run(self) -> None:
        c, C, CT = self.client, self.base, self.CT
        self.seed_feeding_records()
        rec = self.ids["records"]

        section("2. 登记报销单：一张实喂记录最多一张单；必须是正量实喂")
        c1 = c.ok(C, "POST", "/api/v1/meal-reimbursements",
                  {"claim_id": "CLM-20261201",
                   "feeding_event_id": rec["2026-12-01"]["fed_event_id"],
                   "requested_amount_cents": 9000,
                   "note": "12月1日早餐垫付餐费（90.00 元申请）"}, CT)["claim"]
        c2 = c.ok(C, "POST", "/api/v1/meal-reimbursements",
                  {"claim_id": "CLM-20261208",
                   "feeding_event_id": rec["2026-12-08"]["fed_event_id"],
                   "requested_amount_cents": 10000,
                   "note": "12月8日早餐垫付餐费（100.00 元申请）"}, CT)["claim"]
        show({"CLM-20261201": {k: c1[k] for k in
                               ("claim_id", "station_id", "feeding_day",
                                "requested_amount_cents", "status",
                                "settlement_state")},
              "CLM-20261208": {k: c2[k] for k in
                               ("claim_id", "station_id", "feeding_day",
                                "requested_amount_cents", "status",
                                "settlement_state")},
              "feeding_record_anchor": c1["feeding_record"]},
             "两张单的归属站点/日期直接快照自实喂记录（均为 home_a）。")
        # 同一实喂记录重复建单 -> 409。
        c.error(C, "POST", "/api/v1/meal-reimbursements",
                {"claim_id": "CLM-DUP",
                 "feeding_event_id": rec["2026-12-01"]["fed_event_id"],
                 "requested_amount_cents": 100}, CT, status=409)
        print("  [反例] 同一实喂记录关联第二张报销单被拒绝 (409)")
        # 零量拒食记录不能作为报销锚点 -> 422。
        c.error(C, "POST", "/api/v1/meal-reimbursements",
                {"claim_id": "CLM-REFUSED",
                 "feeding_event_id": rec["2026-12-01"]["refused_event_id"],
                 "requested_amount_cents": 100}, CT, status=422)
        print("  [反例] 零量拒食记录不能登记报销 (422)")

        section("3. 登记两笔有用途限制的捐款（整数分；站点 + 含首尾日期范围）")
        d1 = c.ok(C, "POST", "/api/v1/donations",
                  {"donation_id": "DON-BROAD", "amount_cents": 18000,
                   "station_ids": ["home_a"],
                   "valid_from": "2026-12-01", "valid_to": "2026-12-08",
                   "note": "爱心基金：Home A 12月上旬餐费"}, CT)["donation"]
        d2 = c.ok(C, "POST", "/api/v1/donations",
                  {"donation_id": "DON-D08", "amount_cents": 10000,
                   "station_id": "home_a",
                   "valid_from": "2026-12-08", "valid_to": "2026-12-08",
                   "note": "定向捐款：仅 12月8日"}, CT)["donation"]
        show({"DON-BROAD": {k: d1[k] for k in
                            ("donation_id", "received_amount_cents", "station_ids",
                             "valid_from", "valid_to", "balance_cents")},
              "DON-D08": {k: d2[k] for k in
                          ("donation_id", "received_amount_cents", "station_ids",
                           "valid_from", "valid_to", "balance_cents")}},
             "DON-BROAD 180.00 元覆盖 12-01..12-08；DON-D08 100.00 元仅覆盖 12-08。")

        section("4. 财务一次性核准（不超过申请额）；系统给出当前未付分摊方案")
        a1 = c.ok(C, "POST", "/api/v1/meal-reimbursements/CLM-20261201/approve",
                  {"approval_id": "APR-C1", "approved_amount_cents": 8000}, CT)
        a2 = c.ok(C, "POST", "/api/v1/meal-reimbursements/CLM-20261208/approve",
                  {"approval_id": "APR-C2", "approved_amount_cents": 10000}, CT)
        c1 = a1["claim"]
        c2 = a2["claim"]
        before = {**plan_map(c1), **plan_map(c2)}
        show({"approved": {"CLM-20261201": c1["approved_amount_cents"],
                           "CLM-20261208": c2["approved_amount_cents"]},
              "before_refund_plan": [
                  {"claim": k[0], "donation": k[1], "amount_cents": v}
                  for k, v in sorted(before.items())]},
             "核准后未付分摊：C1=80.00 元、C2=100.00 元 initially 都由 DON-BROAD 承担，"
             "DON-D08 暂时闲置（求解器的一种可行分配）。")
        # 核准额超过申请额必须被拒。
        c.error(C, "POST", "/api/v1/meal-reimbursements/CLM-20261201/approve",
                {"approval_id": "APR-BAD", "approved_amount_cents": 9001}, CT, status=409)
        print("  [反例] 对已核准单再次核准被拒绝 (409)")

        section("5. 关键场景：退回 DON-BROAD 部分捐款 100.00 元，"
                "靠挪动未付资助使操作成功")
        rf = c.ok(C, "POST", "/api/v1/donations/DON-BROAD/refunds",
                  {"refund_id": "REF-BROAD-1", "amount_cents": 10000,
                   "reason": "捐款方退回未使用的部分捐款"}, CT)
        after_plan = [(p["claim_id"], p["donation_id"], p["amount_cents"])
                      for p in rf["coverage"]["plan"]]
        c1_after = c.ok(C, "GET", "/api/v1/meal-reimbursements/CLM-20261201",
                        headers=CT)["claim"]
        c2_after = c.ok(C, "GET", "/api/v1/meal-reimbursements/CLM-20261208",
                        headers=CT)["claim"]
        moved = []
        for cid in ("CLM-20261201", "CLM-20261208"):
            old = {k[1]: v for k, v in before.items() if k[0] == cid}
            new = {p["donation_id"]: p["amount_cents"]
                   for p in (c1_after if cid == "CLM-20261201" else c2_after)["coverage_plan"]}
            if old != new:
                moved.append({"claim_id": cid, "before": old, "after": new})
        show({"refund": rf["refund"],
              "coverage_after_refund": after_plan,
              "reallocated": moved},
             "退回 100.00 元后 DON-BROAD 可用余额只剩 80.00 元，恰好只够 C1"
             "（该日只有 BROAD 合格）；C2 的 100.00 元未付承诺被整体挪动到"
             "本来闲置、且日期合格的 DON-D08。操作成功并落定新方案。")
        assert moved, "expected an unpaid reallocation after the refund"
        assert plan_map(c2_after) == {("CLM-20261208", "DON-D08"): 10000}, \
            plan_map(c2_after)
        assert plan_map(c1_after) == {("CLM-20261201", "DON-BROAD"): 8000}, \
            plan_map(c1_after)

        # 同编号同内容重传 -> 取回原结果，不重复退款。
        replay = c.ok(C, "POST", "/api/v1/donations/DON-BROAD/refunds",
                      {"refund_id": "REF-BROAD-1", "amount_cents": 10000,
                       "reason": "捐款方退回未使用的部分捐款"}, CT)
        assert replay["duplicate"] is True
        d1_now = c.ok(C, "GET", "/api/v1/donations/DON-BROAD", headers=CT)["donation"]
        assert d1_now["refunded_amount_cents"] == 10000
        print("  幂等重传 REF-BROAD-1 返回原结果，DON-BROAD 已退仍为 10000 分")
        # 同编号改内容 -> 冲突。
        st, payload = c.error(C, "POST", "/api/v1/donations/DON-BROAD/refunds",
                               {"refund_id": "REF-BROAD-1", "amount_cents": 100}, CT,
                               status=409, code="idempotency_conflict")
        print("  [反例] 同一退款编号改金额 -> 409 idempotency_conflict")
        # 再退 1.00 元都会让 C1 的 80.00 元无人可覆盖 -> 整笔拒绝、回滚。
        st, payload = c.error(C, "POST", "/api/v1/donations/DON-BROAD/refunds",
                              {"refund_id": "REF-BROAD-2", "amount_cents": 100}, CT,
                              status=409, code="coverage_insufficient")
        print("  [反例] 多退 1.00 元会击穿 C1 承诺 -> 409 coverage_insufficient，整笔拒绝")
        d1_now = c.ok(C, "GET", "/api/v1/donations/DON-BROAD", headers=CT)["donation"]
        assert d1_now["refunded_amount_cents"] == 10000, d1_now
        c1_again = c.ok(C, "GET", "/api/v1/meal-reimbursements/CLM-20261201",
                        headers=CT)["claim"]
        assert plan_map(c1_again) == {("CLM-20261201", "DON-BROAD"): 8000}
        print("  拒绝后退款额与未付方案均保持不变（事务回滚）")
        # 超过捐款余额的退款 -> 409。
        c.error(C, "POST", "/api/v1/donations/DON-D08/refunds",
                {"refund_id": "REF-D08-TOOBIG", "amount_cents": 10001}, CT, status=409)
        print("  [反例] 退款超过捐款余额 -> 409")

        section("6. 部分到账：PAY-C2-1 指令 100.00 元，银行只划扣 40.00 元即结案")
        p1 = c.ok(C, "POST", "/api/v1/meal-reimbursements/CLM-20261208/payments",
                  {"payment_id": "PAY-C2-1"}, CT)["payment"]
        assert p1["amount_cents"] == 10000
        print(f"  开指令 {p1['payment_id']}，金额=当时尚欠核准额 "
              f"{p1['amount_cents']} 分（同一时间只能有一张未结案指令）")
        c.error(C, "POST", "/api/v1/meal-reimbursements/CLM-20261208/payments",
                {"payment_id": "PAY-C2-DUP"}, CT, status=409)
        print("  [反例] 未结案期间再开指令 -> 409 open_payment_exists")

        flow1 = c.ok(C, "POST", "/api/v1/bank/flows",
                     {"payment_id": "PAY-C2-1", "serial_no": "SN-C2-1-0001",
                      "amount_cents": 4000, "occurred_at": "2026-12-09T02:00:00Z"}, CT)
        print("  银行流水到达:", flow1["serial_no"], flow1["amount_cents"],
              "分；此时尚无结案回执 ->", flow1["payment"]["closure_state"])
        # 流水凭全局流水号重传：同号同内容（含可选字段）取回原结果。
        flow_body = {"payment_id": "PAY-C2-1", "serial_no": "SN-C2-1-0001",
                     "amount_cents": 4000, "occurred_at": "2026-12-09T02:00:00Z"}
        flow1_replay = c.ok(C, "POST", "/api/v1/bank/flows", dict(flow_body), CT)
        assert flow1_replay["duplicate"] is True
        print("  流水重传返回原结果 duplicate=true（不会重复入账）")
        clo1 = c.ok(C, "POST", "/api/v1/bank/closures",
                    {"payment_id": "PAY-C2-1", "closure_id": "CLO-C2-1",
                     "serial_numbers": ["SN-C2-1-0001"]}, CT)
        show(clo1["payment"], "结案回执收齐且校验通过：允许部分付款，指令结案，实付分摊落定")
        assert clo1["payment"]["closure_state"] == "closed"
        assert clo1["payment"]["settled_cents"] == 4000
        assert clo1["payment"]["paid_allocations"] == [
            {"donation_id": "DON-D08", "amount_cents": 4000}]

        c2 = c.ok(C, "GET", "/api/v1/meal-reimbursements/CLM-20261208",
                  headers=CT)["claim"]
        d2 = c.ok(C, "GET", "/api/v1/donations/DON-D08", headers=CT)["donation"]
        show({"claim_C2": {"approved": c2["approved_amount_cents"],
                           "paid": c2["paid_amount_cents"],
                           "outstanding": c2["outstanding_amount_cents"],
                           "state": c2["settlement_state"]},
              "donation_D2": {"received": d2["received_amount_cents"],
                               "paid": d2["paid_amount_cents"],
                               "refunded": d2["refunded_amount_cents"],
                               "balance": d2["balance_cents"],
                               "supported_claims": d2["supported_claims"],
                               "planned_claims": d2["planned_claims"]}},
             "实付 40.00 元按原方案分摊到 DON-D08 并永久保留；DON-D08 余额 "
             "60.00 元恰好覆盖 C2 尚欠的 60.00 元。")
        assert c2["paid_amount_cents"] == 4000
        assert c2["outstanding_amount_cents"] == 6000
        assert d2["balance_cents"] == 6000

        section("7. 结清余款：为尚欠 60.00 元开新指令；结案回执先于流水乱序到达")
        p2 = c.ok(C, "POST", "/api/v1/meal-reimbursements/CLM-20261208/payments",
                  {"payment_id": "PAY-C2-2"}, CT)["payment"]
        assert p2["amount_cents"] == 6000, p2
        print(f"  结案后开新指令 {p2['payment_id']}，金额=新的尚欠额 "
              f"{p2['amount_cents']} 分")
        clo2_first = c.ok(C, "POST", "/api/v1/bank/closures",
                          {"payment_id": "PAY-C2-2", "closure_id": "CLO-C2-2",
                           "serial_numbers": ["SN-C2-2-0001"]}, CT)
        print("  结案回执先到 ->", clo2_first["payment"]["closure_state"],
              "缺流水:", clo2_first["payment"].get("missing_serials"),
              "（指令承诺完整保留，不提前结案）")
        assert clo2_first["payment"]["closure_state"] == "awaiting_flows"
        flow2 = c.ok(C, "POST", "/api/v1/bank/flows",
                     {"payment_id": "PAY-C2-2", "serial_no": "SN-C2-2-0001",
                      "amount_cents": 6000}, CT)
        print("  流水后到，收齐即结案 ->", flow2["payment"]["closure_state"],
              "结算额:", flow2["payment"]["settled_cents"], "分；"
              "分摊:", flow2["payment"]["paid_allocations"])
        assert flow2["payment"]["closure_state"] == "closed"
        assert flow2["payment"]["settled_cents"] == 6000
        # 结案回执重传仍取回原受理结果。
        clo2_replay = c.ok(C, "POST", "/api/v1/bank/closures",
                           {"payment_id": "PAY-C2-2", "closure_id": "CLO-C2-2",
                            "serial_numbers": ["SN-C2-2-0001"]}, CT)
        assert clo2_replay["duplicate"] is True
        # 结案后新流水（清单外）必须拒收。
        st, payload = c.error(C, "POST", "/api/v1/bank/flows",
                              {"payment_id": "PAY-C2-2", "serial_no": "SN-C2-2-EXTRA",
                               "amount_cents": 1}, CT, status=409)
        print("  [反例] 结案后送达清单外流水 -> 409 拒收")
        c2 = c.ok(C, "GET", "/api/v1/meal-reimbursements/CLM-20261208",
                  headers=CT)["claim"]
        assert c2["settlement_state"] == "fully_paid"
        assert c2["paid_amount_cents"] == 10000
        print("  CLM-20261208 已全额结清：核准 10000 / 已付 10000 / 尚欠 0")

        section("8. 兑现原承诺：用已被退回 100.00 元的 DON-BROAD 剩余 80.00 元结清 C1")
        p1c1 = c.ok(C, "POST", "/api/v1/meal-reimbursements/CLM-20261201/payments",
                    {"payment_id": "PAY-C1-1"}, CT)["payment"]
        assert p1c1["amount_cents"] == 8000
        c.ok(C, "POST", "/api/v1/bank/flows",
             {"payment_id": "PAY-C1-1", "serial_no": "SN-C1-1-0001",
              "amount_cents": 3000}, CT)
        clo_c1 = c.ok(C, "POST", "/api/v1/bank/closures",
                      {"payment_id": "PAY-C1-1", "closure_id": "CLO-C1-1",
                       "serial_numbers": ["SN-C1-1-0001", "SN-C1-1-0002"]}, CT)
        print("  结案清单列出两笔流水，第二笔尚未到达 ->",
              clo_c1["payment"]["closure_state"], clo_c1["payment"].get("missing_serials"))
        flow_c1b = c.ok(C, "POST", "/api/v1/bank/flows",
                        {"payment_id": "PAY-C1-1", "serial_no": "SN-C1-1-0002",
                         "amount_cents": 5000}, CT)
        assert flow_c1b["payment"]["closure_state"] == "closed"
        assert flow_c1b["payment"]["settled_cents"] == 8000
        assert flow_c1b["payment"]["paid_allocations"] == [
            {"donation_id": "DON-BROAD", "amount_cents": 8000}]

        section("9. 财务查询与最终对账（核准 / 已付 / 尚欠 / 结案；捐款视角）")
        claims = c.ok(C, "GET", "/api/v1/meal-reimbursements", headers=CT)["claims"]
        for cl in claims:
            detail = c.ok(C, "GET", f"/api/v1/meal-reimbursements/{cl['claim_id']}",
                          headers=CT)["claim"]
            show({
                "claim_id": detail["claim_id"],
                "attribution": {"station_id": detail["station_id"],
                                "feeding_day": detail["feeding_day"],
                                "pet_now_station": "home_b (moved after the feed)"},
                "amounts_cents": {"requested": detail["requested_amount_cents"],
                                  "approved": detail["approved_amount_cents"],
                                  "paid": detail["paid_amount_cents"],
                                  "outstanding": detail["outstanding_amount_cents"]},
                "state": detail["settlement_state"],
                "payment_orders": [
                    {"payment_id": p["payment_id"], "amount_cents": p["amount_cents"],
                     "status": p["status"], "settled_cents": p["settled_cents"],
                     "closure_state": p["closure_state"],
                     "flow_serials": [f["serial_no"] for f in p["flows"]],
                     "allocations": p["paid_allocations"]}
                    for p in detail["payment_orders"]],
            }, f"报销单 {detail['claim_id']}")
        donations = c.ok(C, "GET", "/api/v1/donations", headers=CT)["donations"]
        for d in donations:
            show({
                "donation_id": d["donation_id"],
                "scope": {"stations": d["station_ids"],
                          "valid_from": d["valid_from"], "valid_to": d["valid_to"]},
                "ledger_cents": {"received": d["received_amount_cents"],
                                 "refunded": d["refunded_amount_cents"],
                                 "paid": d["paid_amount_cents"],
                                 "balance": d["balance_cents"]},
                "supported_claims": d["supported_claims"],
                "refunds": d["refunds"],
            }, f"捐款 {d['donation_id']}：余额 = 实收 - 已付 - 已退")

        # 最终不变量自检。
        final_claims = {cl["claim_id"]: c.ok(
            C, "GET", f"/api/v1/meal-reimbursements/{cl['claim_id']}",
            headers=CT)["claim"] for cl in claims}
        for cid, cl in final_claims.items():
            assert cl["outstanding_amount_cents"] == 0, cid
            assert cl["paid_amount_cents"] == cl["approved_amount_cents"], cid
            assert all(p["status"] == "closed" for p in cl["payment_orders"]), cid
        for d in donations:
            assert d["balance_cents"] == (
                d["received_amount_cents"] - d["refunded_amount_cents"]
                - d["paid_amount_cents"]), d["donation_id"]
            assert d["balance_cents"] >= 0
        total_refunded = sum(d["refunded_amount_cents"] for d in donations)
        total_paid = sum(d["paid_amount_cents"] for d in donations)
        assert total_refunded == 10000 and total_paid == 18000
        section("10. 演练结论")
        print("  - 退回部分捐款后，未付资助可全局重新分配：需要挪动的操作成功，")
        print("    资金不足的退款/核准整笔拒绝，事务原子回滚。")
        print("  - 部分付款（4000/10000）结案后，凭新指令结清余款 6000；")
        print("    乱序回执、编号重传、同号改内容冲突、结案后清单外流水均按规则处理。")
        print("  - 已付分摊永久保留；两张报销单最终全额兑现，两笔捐款账实相符：")
        print(f"    总实收 28000 分 = 已付 {total_paid} + 已退 {total_refunded} "
              f"+ 余额 {sum(d['balance_cents'] for d in donations)}。")
        print(f"\nDEMO OK — 数据库保留在 {self.workdir}（进程已停止）。")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workdir", help="数据库/日志目录（默认新建临时目录）")
    parser.add_argument("--port", type=int, default=None, help="central 端口（默认自动选择）")
    parser.add_argument("--token", default=TOKEN, help="X-Central-Token")
    args = parser.parse_args(argv)
    workdir = Path(args.workdir) if args.workdir else Path(
        tempfile.mkdtemp(prefix="petmeal-reim-demo-"))
    port = args.port or free_port(8820)
    demo = ReimbursementDemo(workdir, port, args.token)
    try:
        demo.start()
        demo.run()
    finally:
        demo.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
