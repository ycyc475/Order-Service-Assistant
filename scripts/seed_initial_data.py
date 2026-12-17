"""Deterministic database seeder & product items backfill: 1 admin, 10 users, 39 orders."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from support_agent.auth.passwords import hash_password
from support_agent.db.session import create_db_engine, create_session_factory
from support_agent.models.enums import OrderStatus
from support_agent.models.tables import Account, Order, TenantRiskPolicy

TENANT_ID = "tenant-demo"
ADMIN_PASSWORD = "Admin@123456"
USER_PASSWORD = "User@123456"

ADMIN_SPEC: dict[str, str] = {
    "username": "admin",
    "actor_id": "admin-001",
    "channel": "OPERATOR",
    "role": "SUPERVISOR",
    "display_name": "系统管理员（主管）",
}

# Tuple format per order:
# (order_id, status, amount, risk_flagged, carrier, tracking_no, item_name, category, spec)
USERS_DATA: list[dict[str, Any]] = [
    {
        "username": "user01",
        "actor_id": "user-001",
        "display_name": "陈明",
        "phone": "13800010001",
        "province": "上海市",
        "city": "上海市",
        "district": "浦东新区",
        "detail": "张江高科博云路 88 号",
        "orders": [
            ("ORD-U01-01", OrderStatus.UNSHIPPED, "39.90", False, "SF", "SF100101", "便携不锈钢保温杯", "家居水具", "雾霾蓝 / 450ml"),
            ("ORD-U01-02", OrderStatus.UNSHIPPED, "199.00", False, "JD", "JD100102", "主动降噪无线蓝牙耳机", "数码配件", "极夜黑"),
            ("ORD-U01-03", OrderStatus.SHIPPED, "88.00", False, "SF", "SF100103", "纯棉加绒连帽卫衣", "秋冬服饰", "深灰 / L码"),
            ("ORD-U01-04", OrderStatus.DELIVERED, "459.00", False, "YTO", "YTO100104", "极寒防风鹅绒羽绒服", "冬装外套", "曜石黑 / L码"),
        ],
    },
    {
        "username": "user02",
        "actor_id": "user-002",
        "display_name": "林婉清",
        "phone": "13800010002",
        "province": "北京市",
        "city": "北京市",
        "district": "海淀区",
        "detail": "中关村南大街 12 号",
        "orders": [
            ("ORD-U02-01", OrderStatus.UNSHIPPED, "45.00", False, "JD", "JD100201", "玻尿酸补水保湿面膜礼盒", "美妆护肤", "10片装"),
            ("ORD-U02-02", OrderStatus.SHIPPED, "260.00", False, "SF", "SF100202", "轻盈白鸭绒中长款羽绒服", "冬装外套", "米白色 / M码"),
            ("ORD-U02-03", OrderStatus.UNSHIPPED, "520.00", True, "SF", "SF100203", "智能意式半自动咖啡机", "厨房小电", "奶白 / 20Bar"),
        ],
    },
    {
        "username": "user03",
        "actor_id": "user-003",
        "display_name": "张伟",
        "phone": "13800010003",
        "province": "浙江省",
        "city": "杭州市",
        "district": "西湖区",
        "detail": "文三路 259 号",
        "orders": [
            ("ORD-U03-01", OrderStatus.UNSHIPPED, "29.00", False, "YTO", "YTO100301", "编织快充 Type-C 数据线", "数码配件", "2米 / 100W"),
            ("ORD-U03-02", OrderStatus.UNSHIPPED, "48.50", False, "YTO", "YTO100302", "铝合金折叠笔记本支架", "办公外设", "深空灰"),
            ("ORD-U03-03", OrderStatus.SHIPPED, "149.00", False, "SF", "SF100303", "轻弹透气跑步运动鞋", "运动鞋服", "白色 / 42码"),
            ("ORD-U03-04", OrderStatus.DELIVERED, "320.00", False, "JD", "JD100304", "复古慢跑防滑运动鞋", "运动鞋服", "灰白 / 42码"),
            ("ORD-U03-05", OrderStatus.SHIPPED, "79.00", True, "ZTO", "ZTO100305", "加厚羊羔毛保暖马甲", "冬装外套", "藏青 / XL码"),
        ],
    },
    {
        "username": "user04",
        "actor_id": "user-004",
        "display_name": "周雨桐",
        "phone": "13800010004",
        "province": "广东省",
        "city": "深圳市",
        "district": "南山区",
        "detail": "科技园科苑路 15 号",
        "orders": [
            ("ORD-U04-01", OrderStatus.UNSHIPPED, "35.00", False, "SF", "SF100401", "丝绒哑光口红套装", "美妆护肤", "豆沙红"),
            ("ORD-U04-02", OrderStatus.SHIPPED, "128.00", False, "SF", "SF100402", "复古高腰直筒牛仔裤", "休闲服饰", "浅蓝 / S码"),
            ("ORD-U04-03", OrderStatus.DELIVERED, "680.00", False, "JD", "JD100403", "静音万向轮登机行李箱", "出行箱包", "20寸 / 香槟金"),
            ("ORD-U04-04", OrderStatus.UNSHIPPED, "210.00", False, "JD", "JD100404", "防风立领轻薄羽绒服", "冬装外套", "燕麦色 / S码"),
        ],
    },
    {
        "username": "user05",
        "actor_id": "user-005",
        "display_name": "王浩然",
        "phone": "13800010005",
        "province": "江苏省",
        "city": "南京市",
        "district": "鼓楼区",
        "detail": "中山北路 200 号",
        "orders": [
            ("ORD-U05-01", OrderStatus.UNSHIPPED, "50.00", False, "ZTO", "ZTO100501", "无线静音人体工学鼠标", "办公外设", "星河灰"),
            ("ORD-U05-02", OrderStatus.UNSHIPPED, "180.00", False, "SF", "SF100502", "三模热插拔机械键盘", "办公外设", "87键 / 红轴"),
            ("ORD-U05-03", OrderStatus.SHIPPED, "95.00", False, "JD", "JD100503", "户外防泼水冲锋羽绒服", "冬装外套", "军绿色 / XL码"),
        ],
    },
    {
        "username": "user06",
        "actor_id": "user-006",
        "display_name": "刘思涵",
        "phone": "13800010006",
        "province": "四川省",
        "city": "成都市",
        "district": "高新区",
        "detail": "天府大道北段 1700 号",
        "orders": [
            ("ORD-U06-01", OrderStatus.UNSHIPPED, "19.90", False, "YTO", "YTO100601", "无火香薰精油扩香瓶", "家居香氛", "白茶味 / 120ml"),
            ("ORD-U06-02", OrderStatus.UNSHIPPED, "38.00", False, "YTO", "YTO100602", "加厚珊瑚绒居家睡衣", "居家服饰", "樱花粉 / M码"),
            ("ORD-U06-03", OrderStatus.UNSHIPPED, "42.00", False, "SF", "SF100603", "护眼可调光桌面台灯", "家居灯具", "充电款"),
            ("ORD-U06-04", OrderStatus.SHIPPED, "310.00", False, "SF", "SF100604", "智能微压迷你电饭煲", "厨房小电", "2L / 奶酪白"),
            ("ORD-U06-05", OrderStatus.DELIVERED, "899.00", True, "JD", "JD100605", "负离子高速吹风机礼盒", "个护电器", "星耀紫"),
        ],
    },
    {
        "username": "user07",
        "actor_id": "user-007",
        "display_name": "赵子昂",
        "phone": "13800010007",
        "province": "湖北省",
        "city": "武汉市",
        "district": "洪山区",
        "detail": "珞喻路 1037 号",
        "orders": [
            ("ORD-U07-01", OrderStatus.UNSHIPPED, "49.90", False, "JD", "JD100701", "超轻碳素羽毛球拍", "运动健身", "单拍 / 4U"),
            ("ORD-U07-02", OrderStatus.SHIPPED, "165.00", False, "SF", "SF100702", "减震防滑篮球运动鞋", "运动鞋服", "黑红 / 43码"),
            ("ORD-U07-03", OrderStatus.DELIVERED, "240.00", False, "ZTO", "ZTO100703", "智能心率监测运动手环", "智能穿戴", "石墨黑"),
        ],
    },
    {
        "username": "user08",
        "actor_id": "user-008",
        "display_name": "孙佳宁",
        "phone": "13800010008",
        "province": "广东省",
        "city": "广州市",
        "district": "天河区",
        "detail": "珠江新城花城大道 66 号",
        "orders": [
            ("ORD-U08-01", OrderStatus.UNSHIPPED, "25.00", False, "SF", "SF100801", "手冲挂耳精品咖啡组合", "食品饮品", "16袋装 / 中深烘"),
            ("ORD-U08-02", OrderStatus.UNSHIPPED, "299.00", False, "SF", "SF100802", "轻奢真皮腋下单肩包", "时尚箱包", "焦糖棕"),
            ("ORD-U08-03", OrderStatus.SHIPPED, "135.00", False, "YTO", "YTO100803", "美利奴羊毛针织开衫", "秋冬服饰", "驼色 / M码"),
            ("ORD-U08-04", OrderStatus.UNSHIPPED, "420.00", True, "JD", "JD100804", "高蓬松度连帽鹅绒羽绒服", "冬装外套", "雾霾蓝 / M码"),
        ],
    },
    {
        "username": "user09",
        "actor_id": "user-009",
        "display_name": "徐嘉豪",
        "phone": "13800010009",
        "province": "陕西省",
        "city": "西安市",
        "district": "雁塔区",
        "detail": "高新路 52 号",
        "orders": [
            ("ORD-U09-01", OrderStatus.UNSHIPPED, "32.00", False, "ZTO", "ZTO100901", "磁吸无线车载手机支架", "汽车用品", "出风口款"),
            ("ORD-U09-02", OrderStatus.SHIPPED, "118.00", False, "SF", "SF100902", "大容量商务双肩电脑包", "出行箱包", "16英寸 / 曜石黑"),
            ("ORD-U09-03", OrderStatus.DELIVERED, "560.00", False, "JD", "JD100903", "高清4K行车记录仪", "汽车用品", "前后双录"),
            ("ORD-U09-04", OrderStatus.SHIPPED, "220.00", False, "SF", "SF100904", "加厚防风三合一冲锋衣", "冬装外套", "岩石灰 / L码"),
            ("ORD-U09-05", OrderStatus.UNSHIPPED, "68.00", False, "YTO", "YTO100905", "全自动折叠晴雨两用伞", "日用百货", "藏青 / 加大款"),
        ],
    },
    {
        "username": "user10",
        "actor_id": "user-010",
        "display_name": "黄诗琪",
        "phone": "13800010010",
        "province": "福建省",
        "city": "厦门市",
        "district": "思明区",
        "detail": "软件园二期望海路 18 号",
        "orders": [
            ("ORD-U10-01", OrderStatus.UNSHIPPED, "44.00", False, "SF", "SF101001", "陶瓷手绘功夫茶具套装", "家居茶具", "青瓷 / 1壶4杯"),
            ("ORD-U10-02", OrderStatus.UNSHIPPED, "350.00", False, "JD", "JD101002", "无线降噪头戴式蓝牙耳机", "数码配件", "铂金银"),
            ("ORD-U10-03", OrderStatus.SHIPPED, "158.00", False, "SF", "SF101003", "极简羊绒围巾礼盒", "秋冬配饰", "燕麦色"),
        ],
    },
]


def _build_logistics(status: OrderStatus, carrier: str, tracking_no: str, city: str) -> dict[str, Any]:
    now = datetime.now(UTC)
    events: list[dict[str, str]] = []
    if status in {OrderStatus.SHIPPED, OrderStatus.DELIVERED}:
        events.append(
            {"time": (now - timedelta(days=2)).isoformat(), "desc": f"{carrier} 仓库已揽收发出"}
        )
        events.append(
            {"time": (now - timedelta(days=1)).isoformat(), "desc": f"快件已到达 {city} 分拨中心"}
        )
    if status == OrderStatus.DELIVERED:
        events.append({"time": (now - timedelta(hours=6)).isoformat(), "desc": "本人已签收，感谢使用"})
    return {"carrier": carrier, "tracking_no": tracking_no, "expedited": False, "events": events}


def main() -> None:
    engine = create_db_engine()
    session_factory = create_session_factory(engine)
    with session_factory() as db:
        if db.get(TenantRiskPolicy, TENANT_ID) is None:
            db.add(
                TenantRiskPolicy(
                    tenant_id=TENANT_ID,
                    l1_refund_amount_limit=Decimal("50.00"),
                    l1_refund_count_30d_limit=2,
                )
            )

        admin_acc = db.scalar(
            select(Account).where(
                Account.tenant_id == TENANT_ID,
                Account.username == ADMIN_SPEC["username"],
                Account.channel == ADMIN_SPEC["channel"],
            )
        )
        if admin_acc is None:
            db.add(
                Account(
                    tenant_id=TENANT_ID,
                    username=ADMIN_SPEC["username"],
                    actor_id=ADMIN_SPEC["actor_id"],
                    channel=ADMIN_SPEC["channel"],
                    role=ADMIN_SPEC["role"],
                    display_name=ADMIN_SPEC["display_name"],
                    password_hash=hash_password(ADMIN_PASSWORD),
                    is_active=True,
                )
            )

        updated_items = 0
        created_orders = 0
        updated_addresses = 0
        for u in USERS_DATA:
            user_addr = {
                "recipient_name": u["display_name"],
                "phone": u["phone"],
                "province": u["province"],
                "city": u["city"],
                "district": u["district"],
                "detail_address": u["detail"],
            }
            existing_user = db.scalar(
                select(Account).where(
                    Account.tenant_id == TENANT_ID,
                    Account.username == u["username"],
                    Account.channel == "USER",
                )
            )
            if existing_user is None:
                db.add(
                    Account(
                        tenant_id=TENANT_ID,
                        username=u["username"],
                        actor_id=u["actor_id"],
                        channel="USER",
                        role="USER",
                        display_name=u["display_name"],
                        password_hash=hash_password(USER_PASSWORD),
                        default_shipping_address=user_addr,
                        is_active=True,
                    )
                )
                updated_addresses += 1
            elif not existing_user.default_shipping_address:
                existing_user.default_shipping_address = user_addr
                updated_addresses += 1

            for (
                order_id,
                status,
                amount_str,
                risk_flagged,
                carrier,
                tracking_no,
                item_name,
                category,
                spec,
            ) in u["orders"]:
                item_list = [
                    {
                        "sku": f"SKU-{order_id}",
                        "name": item_name,
                        "category": category,
                        "spec": spec,
                        "quantity": 1,
                        "unit_price": amount_str,
                    }
                ]
                existing_order = db.get(Order, order_id)
                if existing_order is None:
                    db.add(
                        Order(
                            order_id=order_id,
                            tenant_id=TENANT_ID,
                            owner_user_id=u["actor_id"],
                            order_status=status.value,
                            paid_amount=Decimal(amount_str),
                            risk_flagged=risk_flagged,
                            risk_flag_reason="异常交易风控标记" if risk_flagged else None,
                            shipping_address={
                                "recipient_name": u["display_name"],
                                "phone": u["phone"],
                                "province": u["province"],
                                "city": u["city"],
                                "district": u["district"],
                                "detail_address": u["detail"],
                            },
                            logistics_info=_build_logistics(status, carrier, tracking_no, u["city"]),
                            items=item_list,
                        )
                    )
                    created_orders += 1
                else:
                    existing_order.items = item_list
                    updated_items += 1

        # Also backfill demo orders if present in DB.
        demo_backfill = {
            "ORD-DEMO-L1": [
                {"sku": "SKU-DEMO-CUP", "name": "316不锈钢保温杯", "category": "家居水具", "spec": "奶白色 / 500ml", "quantity": 1, "unit_price": "80.00"}
            ],
            "ORD-DEMO-L2": [
                {"sku": "SKU-DEMO-DOWN", "name": "防风保暖白鸭绒羽绒服", "category": "冬装外套", "spec": "曜石黑 / L码", "quantity": 1, "unit_price": "300.00"}
            ],
            "ORD-DEMO-SHIP": [
                {"sku": "SKU-DEMO-EAR", "name": "主动降噪无线蓝牙耳机", "category": "数码配件", "spec": "云岩白", "quantity": 1, "unit_price": "120.00"}
            ],
            "ORD-DEMO-OTHER": [
                {"sku": "SKU-DEMO-KB", "name": "三模客制化机械键盘", "category": "外设数码", "spec": "雾灰 / 静音轴", "quantity": 1, "unit_price": "500.00"}
            ],
        }
        for oid, items in demo_backfill.items():
            row = db.get(Order, oid)
            if row is not None and not row.items:
                row.items = items
                updated_items += 1

        # Backfill user-demo-1 / user-demo-2 default shipping addresses if present.
        demo_user_addrs = {
            "user-demo-1": {
                "recipient_name": "张三",
                "phone": "13800138000",
                "province": "上海市",
                "city": "上海市",
                "district": "浦东新区",
                "detail_address": "世纪大道 100 号",
            },
            "user-demo-2": {
                "recipient_name": "李四",
                "phone": "13900139000",
                "province": "广东省",
                "city": "深圳市",
                "district": "南山区",
                "detail_address": "科技园南区 18 号",
            },
        }
        for uname, daddr in demo_user_addrs.items():
            acc = db.scalar(
                select(Account).where(
                    Account.tenant_id == TENANT_ID,
                    Account.username == uname,
                    Account.channel == "USER",
                )
            )
            if acc is not None and not acc.default_shipping_address:
                acc.default_shipping_address = daddr
                updated_addresses += 1

        db.commit()
        print(
            f"Backfill complete (tenant={TENANT_ID}): "
            f"created_orders={created_orders}, backfilled_items={updated_items}, "
            f"backfilled_addresses={updated_addresses}"
        )


if __name__ == "__main__":
    main()
