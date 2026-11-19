from sqlalchemy import create_engine, Column, Integer, String, Float, DateTime, Date, ForeignKey, Text, Boolean, UniqueConstraint
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker
import datetime
from config import config

Base = declarative_base()

app_config = config['default']
engine = create_engine(app_config.SQLALCHEMY_DATABASE_URI)
SessionLocal = sessionmaker(bind=engine)


class InspectionObject(Base):
    """巡检对象"""
    __tablename__ = 'inspection_objects'

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)  # 名称
    location = Column(String(100))  # 位置/机房/区域
    device_type = Column(String(50))  # 类型：服务器/网络设备/存储/UPS等
    status = Column(String(20), default='active')  # 状态：active/inactive/maintenance
    description = Column(String(255))  # 描述/备注
    project_url = Column(String(500))  # 项目网址
    sort_order = Column(Integer, default=0)  # 排序序号
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    inspection_records = relationship('InspectionRecord', back_populates='inspection_object')
    metrics = relationship('ObjectMetric', back_populates='inspection_object', cascade='all, delete-orphan')


class ObjectMetric(Base):
    """巡检对象的指标配置"""
    __tablename__ = 'object_metrics'

    id = Column(Integer, primary_key=True)
    object_id = Column(Integer, ForeignKey('inspection_objects.id'), nullable=False)
    key = Column(String(50), nullable=False)       # 指标键名，如 onlinerate
    name = Column(String(50), nullable=False)      # 显示名称，如 在线率
    unit = Column(String(20), default='')           # 单位，如 %
    max_value = Column(Float, default=100)          # 图表Y轴最大值，百分比默认100
    show_in_chart = Column(Boolean, default=True)   # 是否参与可视化
    sort_order = Column(Integer, default=0)         # 排序
    # 阈值设置
    warn_threshold = Column(Float, nullable=True)   # 需关注阈值（为空则不启用）
    error_threshold = Column(Float, nullable=True)  # 异常阈值（为空则不启用）
    threshold_direction = Column(String(2), default='lt')  # lt=小于触发, gt=大于触发

    inspection_object = relationship('InspectionObject', back_populates='metrics')


class InspectionRecord(Base):
    """巡检记录"""
    __tablename__ = 'inspection_records'

    id = Column(Integer, primary_key=True)
    point_id = Column(Integer, nullable=False, default=0)  # 兼容旧数据库，非ORM关系
    object_id = Column(Integer, ForeignKey('inspection_objects.id'), nullable=False)
    inspector_id = Column(Integer, ForeignKey('inspectors.id'))  # 巡检人员
    result = Column(String(20), nullable=False)  # 巡检结果：正常/异常/合格/不合格
    status_detail = Column(Text)  # 状态详情：设备运行状态、温度、负载等
    metrics = Column(Text)  # JSON: 结构化指标值 {"onlinerate": "84.79", "online": "574", ...}
    notes = Column(Text)  # 备注/问题描述
    timestamp = Column(DateTime, default=datetime.datetime.utcnow)  # 巡检时间

    inspection_object = relationship('InspectionObject', back_populates='inspection_records')
    inspector = relationship('Inspector', back_populates='inspection_records')


class Inspector(Base):
    """巡检人员/班组"""
    __tablename__ = 'inspectors'

    id = Column(Integer, primary_key=True)
    name = Column(String(50), nullable=False)  # 姓名
    team = Column(String(50))  # 所属班组/部门
    contact = Column(String(100))  # 联系方式（电话/邮箱）
    username = Column(String(50), unique=True, nullable=True)  # 登录用户名
    password = Column(String(200), nullable=True)  # 登录密码（werkzeug hash）
    is_admin = Column(Boolean, default=False)  # 管理员权限
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    inspection_records = relationship('InspectionRecord', back_populates='inspector')


class DailyListRecord(Base):
    """日列表快照（群成员、粉丝列表等计数模式数据）"""
    __tablename__ = 'daily_list_records'

    id = Column(Integer, primary_key=True)
    object_id = Column(Integer, ForeignKey('inspection_objects.id'), nullable=False)
    date = Column(Date, nullable=False)                      # 记录日期
    content_type = Column(String(50), default='list')        # 内容类型
    items = Column(Text)                                     # JSON 数组：去重后的列表
    count = Column(Integer, default=0)                       # 去重后计数
    raw_count = Column(Integer, default=0)                   # 原始识别条目数
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    inspection_object = relationship('InspectionObject')

    __table_args__ = (
        UniqueConstraint('object_id', 'date', 'content_type', name='uq_daily_list'),
    )


class Ticket(Base):
    """工单"""
    __tablename__ = 'tickets'

    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)              # 标题
    description = Column(Text)                               # 问题描述
    status = Column(String(20), default='open', nullable=False)
    # open=待处理 / in_progress=处理中 / pending=挂起 / resolved=已解决 / closed=已关闭
    priority = Column(String(20), default='medium', nullable=False)
    # low / medium / high / critical
    object_id = Column(Integer, ForeignKey('inspection_objects.id'))        # 关联巡检对象（可选）
    record_id = Column(Integer, ForeignKey('inspection_records.id'))        # 关联巡检记录（可选，异常转工单）
    created_by_id = Column(Integer, ForeignKey('inspectors.id'))            # 创建人
    assigned_to_id = Column(Integer, ForeignKey('inspectors.id'))           # 负责人
    result_note = Column(Text)                               # 处理结果
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)
    resolved_at = Column(DateTime)                           # 解决/关闭时间

    inspection_object = relationship('InspectionObject')
    inspection_record = relationship('InspectionRecord')
    creator = relationship('Inspector', foreign_keys=[created_by_id])
    assignee = relationship('Inspector', foreign_keys=[assigned_to_id])
    comments = relationship('TicketComment', back_populates='ticket',
                            cascade='all, delete-orphan', order_by='TicketComment.created_at')


class TicketComment(Base):
    """工单评论/处理记录"""
    __tablename__ = 'ticket_comments'

    id = Column(Integer, primary_key=True)
    ticket_id = Column(Integer, ForeignKey('tickets.id'), nullable=False)
    author_id = Column(Integer, ForeignKey('inspectors.id'))
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    ticket = relationship('Ticket', back_populates='comments')
    author = relationship('Inspector')


class TodoTask(Base):
    """待办任务（临时 / 周期固定）"""
    __tablename__ = 'todo_tasks'

    id = Column(Integer, primary_key=True)
    title = Column(String(200), nullable=False)              # 待办内容
    notes = Column(Text)                                     # 补充说明
    # 任务来源：adhoc=临时待办 / routine=周期固定待办
    task_type = Column(String(20), default='adhoc', nullable=False)
    # 周期待办重复规则：daily=每天 / weekdays=工作日 / weekly=每周 / none=不重复
    repeat_rule = Column(String(20), default='none')
    # weekly 时生效：0=周一 ... 6=周日，可存 "1,3,5" 这样的多选
    repeat_days = Column(String(20))
    # 执行日期（临时待办指定哪天做；周期待办为生成实例的日期）
    due_date = Column(Date)                                  # 计划执行日期
    # 状态：pending=待完成 / done=已完成 / skipped=已跳过 / expired=已过期
    status = Column(String(20), default='pending', nullable=False)
    done_at = Column(DateTime)                               # 完成时间
    done_note = Column(Text)                                 # 完成备注/结果
    # 创建自（前一天添加次日待办的标记）
    planned_from_date = Column(Date)                         # 计划创建日期（哪天添加的）
    # 来源模板 id（周期实例指向生成它的周期待办本体；模板自身为空）
    template_id = Column(Integer, ForeignKey('todo_tasks.id'))
    created_by_id = Column(Integer, ForeignKey('inspectors.id'))
    created_at = Column(DateTime, default=datetime.datetime.utcnow)

    creator = relationship('Inspector', foreign_keys=[created_by_id])


class DailyReport(Base):
    """日报 / 周报"""
    __tablename__ = 'daily_reports'

    id = Column(Integer, primary_key=True)
    # report_type: daily=日报 / weekly=周报
    report_type = Column(String(10), default='daily', nullable=False)
    # 报告归属日期（日报=当天；周报=起始日）
    report_date = Column(Date, nullable=False)
    # 周报的结束日期（日报为空）
    end_date = Column(Date)
    # 报告标题（如「2026-11-09 日报」「2026-11-03 ~ 11-09 周报」）
    title = Column(String(200))
    content = Column(Text)                                   # 正文（Markdown/纯文本）
    # 自动汇总的巡检/工单/待办数据快照 JSON
    stats_snapshot = Column(Text)
    created_by_id = Column(Integer, ForeignKey('inspectors.id'))
    created_at = Column(DateTime, default=datetime.datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.datetime.utcnow, onupdate=datetime.datetime.utcnow)

    creator = relationship('Inspector', foreign_keys=[created_by_id])


def init_db():
    Base.metadata.create_all(engine)

    import sqlite3
    from config import config as app_config_module
    db_path = app_config_module['default'].SQLALCHEMY_DATABASE_URI.replace('sqlite:///', '')
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    TABLE_COLUMNS = {
        'inspection_objects': {
            'name': 'VARCHAR(100) NOT NULL DEFAULT \'\'',
            'location': 'VARCHAR(100)',
            'device_type': 'VARCHAR(50)',
            'status': 'VARCHAR(20) DEFAULT \'active\'',
            'description': 'VARCHAR(255)',
            'project_url': 'VARCHAR(500)',
            'sort_order': 'INTEGER DEFAULT 0',
            'created_at': 'DATETIME',
        },
        'inspection_records': {
            'point_id': 'INTEGER NOT NULL DEFAULT 0',
            'object_id': 'INTEGER NOT NULL',
            'inspector_id': 'INTEGER',
            'result': 'VARCHAR(20) NOT NULL DEFAULT \'正常\'',
            'status_detail': 'TEXT',
            'metrics': 'TEXT',
            'notes': 'TEXT',
            'timestamp': 'DATETIME',
        },
        'inspectors': {
            'name': 'VARCHAR(50) NOT NULL DEFAULT \'\'',
            'team': 'VARCHAR(50)',
            'contact': 'VARCHAR(100)',
            'username': 'VARCHAR(50)',
            'password': 'VARCHAR(200)',
            'is_admin': 'BOOLEAN DEFAULT 0',
            'created_at': 'DATETIME',
        },
        'object_metrics': {
            'object_id': 'INTEGER NOT NULL',
            'key': 'VARCHAR(50) NOT NULL',
            'name': 'VARCHAR(50) NOT NULL',
            'unit': 'VARCHAR(20) DEFAULT \'\'',
            'max_value': 'FLOAT DEFAULT 100',
            'show_in_chart': 'BOOLEAN DEFAULT 1',
            'sort_order': 'INTEGER DEFAULT 0',
        },
        'daily_list_records': {
            'object_id': 'INTEGER NOT NULL',
            'date': 'DATE NOT NULL',
            'content_type': 'VARCHAR(50) DEFAULT \'list\'',
            'items': 'TEXT',
            'count': 'INTEGER DEFAULT 0',
            'raw_count': 'INTEGER DEFAULT 0',
            'created_at': 'DATETIME',
        },
        'todo_tasks': {
            'title': 'VARCHAR(200) NOT NULL DEFAULT \'\'',
            'notes': 'TEXT',
            'task_type': 'VARCHAR(20) DEFAULT \'adhoc\'',
            'repeat_rule': 'VARCHAR(20) DEFAULT \'none\'',
            'repeat_days': 'VARCHAR(20)',
            'due_date': 'DATE',
            'status': 'VARCHAR(20) DEFAULT \'pending\'',
            'done_at': 'DATETIME',
            'done_note': 'TEXT',
            'planned_from_date': 'DATE',
            'template_id': 'INTEGER',
            'created_by_id': 'INTEGER',
            'created_at': 'DATETIME',
        },
        'daily_reports': {
            'report_type': 'VARCHAR(10) DEFAULT \'daily\'',
            'report_date': 'DATE NOT NULL',
            'end_date': 'DATE',
            'title': 'VARCHAR(200)',
            'content': 'TEXT',
            'stats_snapshot': 'TEXT',
            'created_by_id': 'INTEGER',
            'created_at': 'DATETIME',
            'updated_at': 'DATETIME',
        },
    }

    for table, columns in TABLE_COLUMNS.items():
        cursor.execute(f'PRAGMA table_info({table})')
        existing = {row[1] for row in cursor.fetchall()}
        for col_name, col_def in columns.items():
            if col_name not in existing:
                try:
                    cursor.execute(f'ALTER TABLE {table} ADD COLUMN {col_name} {col_def}')
                except sqlite3.OperationalError:
                    pass

    conn.commit()
    conn.close()