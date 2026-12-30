# -*- encoding: utf-8 -*-
r"""
_______________________    _________________________________________
__  __ \__  /____  _/_ |  / /__    |__  __ \___  _/_  ____/__  ____/
_  / / /_  /  __  / __ | / /__  /| |_  / / /__  / _  /    __  __/
/ /_/ /_  /____/ /  __ |/ / _  ___ |  /_/ /__/ /  / /___  _  /___
\____/ /_____/___/  _____/  /_/  |_/_____/ /___/  \____/  /_____/

@File      :   logger.py
@Author    :   lunzhiPenxil仑质
@Contact   :   lunzhipenxil@gmail.com
@License   :   AGPL
@Copyright :   (C) 2020-2026, OlivOS-Team
@Desc      :   None
"""

import OlivaDiceCore
import OlivaDiceLogger

import copy
import time
import uuid
import re
import json
import os
import glob
import traceback
import threading
import requests as req
from contextlib import contextmanager
from functools import wraps

gLoggerIOLockMap = {}
gLoggerIOLockMapGuard = threading.Lock()
gLoggerEntryPending = {}
gLoggerEntryQueueLock = threading.Lock()
gLoggerEntryCondition = threading.Condition(gLoggerEntryQueueLock)
gLoggerForwardFetchSlots = threading.BoundedSemaphore(4)
gLoggerForwardFetchTimeout = 30.0


def get_logger_io_lock(file_path):
    """按规范化路径返回每文件可重入 IO 锁，避免并发初始化竞态并便于跨插件协同加锁。"""
    key = os.path.normcase(os.path.abspath(str(file_path)))
    with gLoggerIOLockMapGuard:
        lock = gLoggerIOLockMap.get(key)
        if lock is None:
            lock = threading.RLock()
            gLoggerIOLockMap[key] = lock
        return lock


def atomic_write_text(file_path, content, encoding='utf-8', retries=5):
    """经同目录唯一临时文件 flush+fsync 后 os.replace 原子替换，防止并发读写产生半截或损坏文件。"""
    target = os.path.abspath(str(file_path))
    parent = os.path.dirname(target)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    tmp_name = '.%s.%d.%d.%s.tmp' % (
        os.path.basename(target),
        os.getpid(),
        threading.get_ident(),
        uuid.uuid4().hex[:8],
    )
    tmp_path = os.path.join(parent, tmp_name)
    try:
        with open(tmp_path, 'w', encoding=encoding) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(max(1, retries)):
            try:
                os.replace(tmp_path, target)
                return
            except PermissionError:
                if attempt >= retries - 1:
                    raise
                time.sleep(0.05 * (attempt + 1))
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def safe_text(value):
    """只转义孤立 Unicode 代理字符，保持正常文本原样写入。"""
    if not isinstance(value, str):
        return value
    try:
        return value.encode('utf-8', errors='backslashreplace').decode('utf-8')
    except Exception:
        return repr(value)


def check_and_process_compatibility():
    # 兼容改为创建文件，只做一次，之后不做
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    compatibility_dir = f'{dataPath}{dataLogPath}{OlivaDiceLogger.data.dataCompatibilityPath}'
    compatibility_flag = f'{compatibility_dir}/{OlivaDiceLogger.data.dataCompatibilityFlagFile}'
    if os.path.exists(compatibility_flag):
        return
    if not os.path.exists(compatibility_dir):
        os.makedirs(compatibility_dir)
    # 执行兼容性处理
    migrate_database_config()
    log_dir = f'{dataPath}{dataLogPath}'
    if os.path.exists(log_dir):
        for ext in ['.olivadicelog', '.trpglog', '_temp.trpglog']:
            pattern = os.path.join(log_dir, f'*{ext}')
            for filepath in glob.glob(pattern):
                filename = os.path.basename(filepath)
                if '_' not in filename.replace('log_', '', 1):
                    base_name = filename[: -len(ext)]
                    clean_name = base_name.replace('log_', '', 1)
                    new_name = f'log_{clean_name}_default{ext}'
                    new_path = os.path.join(log_dir, new_name)
                    if not os.path.exists(new_path):
                        os.rename(filepath, new_path)
    with open(compatibility_flag, 'w', encoding='utf-8') as f:
        f.write(f'已成功于[{time.strftime("%Y-%m-%d %H:%M:%S")}]执行日志文件兼容性处理')


def migrate_database_config():
    for userHash in OlivaDiceCore.userConfig.dictUserConfigData:
        for botHash in OlivaDiceCore.userConfig.dictUserConfigData[userHash]:
            config = OlivaDiceCore.userConfig.dictUserConfigData[userHash][botHash]
            if config.get('userType', '') != 'group':
                continue
            config_note = config.get('configNote')
            if not isinstance(config_note, dict):
                config_note = {}
                config['configNote'] = config_note
            logNowName = config_note.get('logNowName')
            logNameList = config_note.get('logNameList', [])
            logNameTimeDict = config_note.get('logNameTimeDict', {})
            if not isinstance(logNameList, list):
                logNameList = []
            if not isinstance(logNameTimeDict, dict):
                logNameTimeDict = {}
            config_note['logNameList'] = logNameList
            config_note['logNameTimeDict'] = logNameTimeDict
            if logNowName and not logNameList:
                # 从logNowName提取UUID（去掉"log_"前缀）
                log_uuid = logNowName.replace('log_', '', 1)
                # 设置default
                config_note['logActiveName'] = 'default'
                config_note['logNameList'] = ['default']
                config_note['logNameDict'] = {'default': log_uuid}
                config_note['logNameTimeDict']['default'] = {'start_time': 0, 'end_time': 0, 'total_time': 0}
                config_note['logNowName'] = None
                OlivaDiceCore.userConfig.listUserConfigDataUpdate.append(userHash)
            if logNameList:
                # 时间兼容
                for name in logNameList:
                    if name not in logNameTimeDict:
                        logNameTimeDict[name] = {'start_time': 0, 'end_time': 0, 'total_time': 0}
                config_note['logNameTimeDict'] = logNameTimeDict
                OlivaDiceCore.userConfig.listUserConfigDataUpdate.append(userHash)

    for userHash in set(OlivaDiceCore.userConfig.listUserConfigDataUpdate):
        OlivaDiceCore.userConfig.writeUserConfigByUserHash(userHash)
    OlivaDiceCore.userConfig.listUserConfigDataUpdate = []


def init_logger(plugin_event, Proc):
    releaseDir('%s%s' % (OlivaDiceLogger.data.dataPath, OlivaDiceLogger.data.dataLogPath))
    check_and_process_compatibility()
    OlivaDiceCore.crossHook.dictHookFunc['msgHook'] = add_logger_func(OlivaDiceCore.crossHook.dictHookFunc['msgHook'])
    try:
        import OlivOSOnebotV11

        OlivOSOnebotV11.eventRouter.txEvent.doRouter = add_logger_lazy_reply_func(
            OlivOSOnebotV11.eventRouter.txEvent.doRouter
        )
    except Exception:
        traceback.print_exc()


# 时间函数
def format_duration(seconds):
    if seconds <= 0:
        return '0s'

    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    seconds = seconds % 60
    res = ''

    if hours > 0:
        res += f'{hours}h'
    if minutes > 0:
        res += f'{minutes}m'
    if seconds > 0:
        res += f'{seconds}s'

    return res


def add_logger_lazy_reply_func(target_func):
    @wraps(target_func)
    def logger_func(self_arg):
        res = target_func(self_arg)
        try:
            loggerEntryLazyReply(self_arg)
        except Exception:
            traceback.print_exc()
        return res

    return logger_func


def loggerEntryLazyReply(self_arg):
    try:
        import OlivOSOnebotV11

        tmp_event = None
        tmp_funcType = None
        tmp_sender = None
        tmp_dectData = None
        tmp_message = None
        if self_arg.funcType in ['send_msg']:
            if self_arg.params['message_type'] == 'private':
                pass
            elif self_arg.params['message_type'] == 'group':
                tmp_funcType = 'send_group'
        elif self_arg.funcType in ['send_private_msg']:
            pass
        elif self_arg.funcType in ['send_group_msg']:
            tmp_funcType = 'send_group'
        if tmp_funcType == 'send_group':
            tmp_botHash = self_arg.plugin_event.bot_info.hash
            tmp_sender = {'id': str(self_arg.plugin_event.bot_info.id), 'name': 'Bot'}
            tmp_groupId = str(self_arg.params['group_id'])
            tmp_event = self_arg.plugin_event
            tmp_event_new = OlivOSOnebotV11.eventRouter.getEventRegDict(
                botHash=tmp_botHash, key=f'group_message/{tmp_groupId}'
            )
            if tmp_event_new is not None:
                tmp_event = tmp_event_new
            tmp_hostId = OlivOSOnebotV11.eventRouter.getHostIdDict(botHash=tmp_botHash, groupId=tmp_groupId)
            tmp_groupId = OlivOSOnebotV11.eventRouter.getMappingIdDict(tmp_botHash, tmp_groupId)
            tmp_hostId = OlivOSOnebotV11.eventRouter.getMappingIdDict(tmp_botHash, tmp_hostId)
            if tmp_hostId == 'None':
                tmp_hostId = None
            tmp_dectData = [tmp_hostId, tmp_groupId, None]
            tmp_message = OlivOSOnebotV11.eventRouter.paraRvMapper(self_arg.params['message']).get('old_string')
        if (
            tmp_event is not None
            and tmp_funcType is not None
            and tmp_sender is not None
            and tmp_dectData is not None
            and tmp_message is not None
        ):
            loggerEntry(tmp_event, tmp_funcType, tmp_sender, tmp_dectData, tmp_message)
    except Exception:
        traceback.print_exc()


# 记录日志时撤回添加撤回标记
def handle_message_recall(event):
    try:
        with pending_log_entry() as entry:
            _handle_message_recall(event, entry)
    except Exception:
        traceback.print_exc()


def _handle_message_recall(event, entry):
    try:
        message_id = event.data.message_id
        group_id = event.data.group_id
        botHash = event.bot_info.hash
        try:
            import OlivOSOnebotV11

            host_id = OlivOSOnebotV11.eventRouter.getHostIdDict(botHash=botHash, groupId=group_id)
        except Exception:
            host_id = None
        tmp_hagID = f'{host_id}|{group_id}' if host_id else str(group_id)

        if not OlivaDiceCore.userConfig.getUserConfigByKey(
            userId=tmp_hagID,
            userType='group',
            platform=event.platform['platform'],
            userConfigKey='logEnable',
            botHash=event.bot_info.hash,
        ):
            return

        log_name = OlivaDiceCore.userConfig.getUserConfigByKey(
            userId=tmp_hagID,
            userType='group',
            platform=event.platform['platform'],
            userConfigKey='logActiveName',
            botHash=event.bot_info.hash,
        )
        if not log_name:
            return

        log_name_dict = (
            OlivaDiceCore.userConfig.getUserConfigByKey(
                userId=tmp_hagID,
                userType='group',
                platform=event.platform['platform'],
                userConfigKey='logNameDict',
                botHash=event.bot_info.hash,
            )
            or {}
        )
        log_uuid = log_name_dict.get(log_name, str(uuid.uuid4()))
        tmp_logName = f'log_{log_uuid}_{log_name}'
        log_file = f'{OlivaDiceLogger.data.dataPath}{OlivaDiceLogger.data.dataLogPath}/{tmp_logName}.olivadicelog'

        with ordered_log_entry(log_file, entry):
            if not os.path.exists(log_file):
                return

            with get_logger_io_lock(log_file):
                updated_lines = []
                modified = False
                with open(log_file, 'r', encoding='utf-8') as f:
                    for line in f:
                        try:
                            log_entry = json.loads(line.strip())
                            if isinstance(log_entry, dict) and str(log_entry.get('message_id')) == str(message_id):
                                log_entry['deleted'] = True
                                modified = True
                            updated_lines.append(json.dumps(log_entry, ensure_ascii=False) + '\n')
                        except json.JSONDecodeError:
                            continue

                if modified:
                    atomic_write_text(log_file, ''.join(updated_lines))

    except Exception:
        traceback.print_exc()


def add_logger_func(target_func):
    @wraps(target_func)
    def logger_func(*arg, **kwargs):
        res = target_func(*arg, **kwargs)
        loggerEntry(*arg, **kwargs)
        return res

    return logger_func


def is_valid_log_name(name):
    if re.search(r'(?:[\\/:*?"<>|\[\]\x00-\x1F]|&#(?:91|93)|&amp)', name):
        return False

    if name.endswith('.'):
        return False

    return True


def get_log_lines(log_name):
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    dataLogFile = '%s%s/%s.olivadicelog' % (dataPath, dataLogPath, log_name)

    if not os.path.exists(dataLogFile):
        return 0

    try:
        with open(dataLogFile, 'r', encoding='utf-8') as f:
            lines = f.readlines()
            return len(lines)
    except Exception:
        return 0


def check_log_file_exists(log_name):
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    olivadicelog_file = f'{dataPath}{dataLogPath}/{log_name}.olivadicelog'
    trpglog_file = f'{dataPath}{dataLogPath}/{log_name}.trpglog'
    return os.path.exists(olivadicelog_file) and os.path.exists(trpglog_file)


def extract_forward_id_list(tmp_message):
    """从old_string消息文本中提取合并转发消息ID列表"""
    if not isinstance(tmp_message, str):
        return []
    return re.findall(r'\[CQ:forward,id=([^\[\]\s]+)\]', tmp_message)


def remove_forward_code(tmp_message, keep_forward_id_list=None):
    """移除消息中的合并转发CQ码, keep_forward_id_list中的转发码保留(用于兜底未解码的转发)"""
    if not isinstance(tmp_message, str):
        return str(tmp_message)
    tmp_keep_set = set(keep_forward_id_list) if keep_forward_id_list else set()
    return re.sub(
        r'\[CQ:forward,id=([^\[\]\s]+)\]',
        lambda tmp_match: tmp_match.group(0) if tmp_match.group(1) in tmp_keep_set else '',
        tmp_message,
    )


def escape_forward_param(value):
    """转义CQ码参数，避免媒体URL或卡片内容被拆成多个参数。"""
    return str(value).replace('&', '&amp;').replace('[', '&#91;').replace(']', '&#93;').replace(',', '&#44;')


def format_forward_segment(tmp_seg):
    """把单个消息段(dict或str)转为old_string(CQ码)文本"""
    if isinstance(tmp_seg, str):
        return tmp_seg
    if not isinstance(tmp_seg, dict):
        return str(tmp_seg)
    tmp_type = tmp_seg.get('type')
    tmp_data = tmp_seg.get('data')
    if not isinstance(tmp_data, dict):
        tmp_data = tmp_seg
    if tmp_type == 'text' or (tmp_type is None and 'text' in tmp_data):
        return str(tmp_data.get('text', ''))
    if tmp_type == 'at':
        return '[CQ:at,qq=%s]' % escape_forward_param(tmp_data.get('qq', tmp_data.get('id', 'all')))
    if tmp_type == 'face':
        return '[CQ:face,id=%s]' % escape_forward_param(tmp_data.get('id', '0'))
    if tmp_type in ['image', 'record', 'voice', 'audio', 'video']:
        # OneBot的file可能只是文件名，优先保留可供日志渲染器读取的URL。
        tmp_file = get_forward_node_field(tmp_data, ['url', 'file', 'file_id', 'uri'])
        tmp_cq_type = 'record' if tmp_type in ['voice', 'audio'] else tmp_type
        return '[CQ:%s,file=%s]' % (tmp_cq_type, escape_forward_param(tmp_file if tmp_file is not None else ''))
    if tmp_type == 'reply':
        return '[CQ:reply,id=%s]' % escape_forward_param(tmp_data.get('id', ''))
    if tmp_type == 'forward':
        return '[CQ:forward,id=%s]' % escape_forward_param(tmp_data.get('id', tmp_data.get('forward_id', '')))
    if tmp_type == 'json':
        return '[CQ:json,data=%s]' % escape_forward_param(tmp_data.get('data', ''))
    if tmp_type == 'xml':
        return '[CQ:xml,data=%s]' % escape_forward_param(tmp_data.get('data', ''))
    if tmp_type is None:
        return str(tmp_data)
    return '[CQ:%s]' % tmp_type


def format_forward_content(tmp_content):
    """把合并转发节点的content(str/list/其他)统一转为old_string文本"""
    if isinstance(tmp_content, str):
        return tmp_content
    if isinstance(tmp_content, list):
        return ''.join([format_forward_segment(x) for x in tmp_content if x is not None])
    return str(tmp_content)


def get_forward_node_list(plugin_event, forward_id, deadline=None):
    """限时拉取转发节点，超时或拉取并发已满时保留原始转发码。"""
    if deadline is None:
        deadline = time.monotonic() + gLoggerForwardFetchTimeout
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not gLoggerForwardFetchSlots.acquire(blocking=False):
        return None
    completed = threading.Event()
    result = {}

    def fetch():
        try:
            result['response'] = plugin_event.get_forward_msg(forward_id)
        except Exception:
            pass
        finally:
            gLoggerForwardFetchSlots.release()
            completed.set()

    try:
        threading.Thread(target=fetch, daemon=True).start()
    except Exception:
        gLoggerForwardFetchSlots.release()
        return None
    if not completed.wait(max(0.0, deadline - time.monotonic())):
        return None
    # 超时后的后台结果不会补写日志，也不会改变已放行消息的顺序。
    tmp_res = result.get('response')
    if not isinstance(tmp_res, dict):
        return None
    if not tmp_res.get('active', False):
        return None
    tmp_data = tmp_res.get('data')
    if not isinstance(tmp_data, dict):
        return None
    tmp_messages = tmp_data.get('messages')
    if isinstance(tmp_messages, list) and len(tmp_messages) > 0:
        return tmp_messages
    return None


def get_forward_node_field(tmp_data, key_list):
    """按优先级从节点数据中取第一个非空字段"""
    for key_this in key_list:
        if key_this in tmp_data and tmp_data[key_this] is not None and tmp_data[key_this] != '':
            return tmp_data[key_this]
    return None


def decode_forward_nodes(tmp_node_list):
    """把各协议端形态不一的合并转发节点列表统一解析为
    [{'user_id':..., 'name':..., 'message':..., 'time':...}]，无法解析的节点跳过"""
    tmp_res = []
    if not isinstance(tmp_node_list, list):
        return tmp_res
    for tmp_node in tmp_node_list:
        try:
            if not isinstance(tmp_node, dict):
                continue
            tmp_node_data = tmp_node.get('data')
            if not isinstance(tmp_node_data, dict):
                tmp_node_data = tmp_node
            tmp_sender = tmp_node_data.get('sender')
            if not isinstance(tmp_sender, dict):
                tmp_sender = {}
            # 官bot使用node.data的扁平字段，NapCat/LLBot使用sender对象。
            tmp_user_id = get_forward_node_field(tmp_sender, ['user_id', 'uin', 'uid', 'id'])
            if tmp_user_id is None:
                tmp_user_id = get_forward_node_field(tmp_node_data, ['user_id', 'uin', 'uid'])
            if tmp_user_id is None:
                tmp_user_id = get_forward_node_field(tmp_node_data, ['id'])
            tmp_name = get_forward_node_field(tmp_node_data, ['nickname', 'name', 'sender_name', 'user_name'])
            if tmp_name is None:
                tmp_name = get_forward_node_field(tmp_sender, ['card', 'nickname', 'name'])
            tmp_content = get_forward_node_field(tmp_node_data, ['content', 'message', 'text', 'segments', 'msg'])
            tmp_time = get_forward_node_field(tmp_node_data, ['time'])
            if tmp_content is None:
                continue
            tmp_message = format_forward_content(tmp_content)
            if str(tmp_message).strip() == '':
                continue
            if tmp_user_id is None:
                tmp_user_id = -1
            if tmp_name is None:
                tmp_name = 'N/A'
            if not isinstance(tmp_time, int):
                tmp_time = None
            tmp_res.append(
                {
                    'user_id': tmp_user_id,
                    'name': safe_text(str(tmp_name)),
                    'message': safe_text(str(tmp_message)),
                    'time': tmp_time,
                }
            )
        except Exception:
            continue
    # 自定义转发可能让不同昵称共用同一个QQ号；缺失ID也不能统一归入-1。
    tmp_names_by_id = {}
    for tmp_entry in tmp_res:
        tmp_names_by_id.setdefault(str(tmp_entry['user_id']), set()).add(tmp_entry['name'])
    for tmp_entry in tmp_res:
        tmp_source_id = tmp_entry['user_id']
        if str(tmp_source_id) in ['-1', '0'] or len(tmp_names_by_id[str(tmp_source_id)]) > 1:
            # 虚拟ID附加明确后缀，原始日志和导出日志均保留完整标识。
            tmp_identity = json.dumps([str(tmp_source_id), tmp_entry['name']], ensure_ascii=True)
            tmp_virtual_id = uuid.uuid5(uuid.NAMESPACE_URL, 'OlivaDiceLogger.forward:' + tmp_identity)
            tmp_entry['source_user_id'] = tmp_source_id
            tmp_entry['user_id'] = '900%017dVIRTUALID' % (tmp_virtual_id.int % (10 ** 17))
    return tmp_res


def count_forward_nodes(tmp_node_list):
    """统计合并转发节点列表中返回的节点总数(含无法解码的条目), 用于判断是否存在解码失败的节点"""
    if not isinstance(tmp_node_list, list):
        return 0
    return len(tmp_node_list)


@contextmanager
def pending_log_entry():
    """在解析配置前登记入口顺序，仅保留尚未结束的记录。"""
    entry = object()
    with gLoggerEntryCondition:
        gLoggerEntryPending[entry] = None
    try:
        yield entry
    finally:
        # 等待、解析和写入异常都释放登记，不保留闲置日志的状态。
        with gLoggerEntryCondition:
            del gLoggerEntryPending[entry]
            gLoggerEntryCondition.notify_all()


@contextmanager
def ordered_log_entry(data_log_file, entry=None):
    """同一日志按入口顺序处理，目标已明确的不同日志可并行。"""
    if entry is None:
        with pending_log_entry() as entry:
            with ordered_log_entry(data_log_file, entry):
                yield
        return

    def ready():
        for pending_entry, pending_file in gLoggerEntryPending.items():
            if pending_entry is entry:
                return True
            # 较早的入口还未解析出目标时，先等其确认是否属于同一日志。
            if pending_file is None or pending_file == data_log_file:
                return False
        return False

    with gLoggerEntryCondition:
        gLoggerEntryPending[entry] = data_log_file
        gLoggerEntryCondition.notify_all()
        gLoggerEntryCondition.wait_for(ready)
    yield


def write_log_entry(data_log_file, log_dict):
    """线程安全地追加一条日志记录"""
    with get_logger_io_lock(data_log_file):
        with open(data_log_file, 'a+', encoding='utf-8') as dataLogFile_f:
            dataLogFile_f.write('%s\n' % json.dumps(log_dict, ensure_ascii=False))


def loggerEntry(event, funcType, sender, dectData, message):
    # 在读取配置和角色卡前登记，普通消息和撤回共享日志入口顺序。
    with pending_log_entry() as entry:
        _loggerEntry(event, funcType, sender, dectData, message, entry)


def _loggerEntry(event, funcType, sender, dectData, message, entry):
    [host_id, group_id, user_id] = dectData
    tmp_hagID = None
    if host_id is not None and group_id is not None:
        tmp_hagID = '%s|%s' % (str(host_id), str(group_id))
    elif group_id is not None:
        tmp_hagID = str(group_id)
    tmp_name = 'N/A'
    tmp_id = -1
    if 'name' in sender:
        tmp_name = sender['name']
    if 'id' in sender:
        tmp_id = sender['id']
    if funcType in ['recv', 'reply_private', 'reply', 'send_group']:
        active_log_name = OlivaDiceCore.userConfig.getUserConfigByKey(
            userId=tmp_hagID,
            userType='group',
            platform=event.platform['platform'],
            userConfigKey='logActiveName',
            botHash=event.bot_info.hash,
        )
        if active_log_name and OlivaDiceCore.userConfig.getUserConfigByKey(
            userId=tmp_hagID,
            userType='group',
            platform=event.platform['platform'],
            userConfigKey='logEnable',
            botHash=event.bot_info.hash,
        ):
            # 检查事件是否有 message_id，如果没有则跳过
            if not hasattr(event, 'data') or not hasattr(event.data, 'message_id'):
                return
            message_id = event.data.message_id
            message_ref_idx = None
            if event.platform['sdk'] == 'qqGuildv2_link':
                extend_data = getattr(event.data, 'extend', None)
                if isinstance(extend_data, dict):
                    qq_msg_idx = extend_data.get('qq_msg_idx', None)
                    if qq_msg_idx is not None and str(qq_msg_idx).startswith('REFIDX_'):
                        message_ref_idx = str(qq_msg_idx)

            # 检查是否启用使用角色卡名字功能
            log_use_pc_name = OlivaDiceCore.userConfig.getUserConfigByKey(
                userId=tmp_hagID,
                userType='group',
                platform=event.platform['platform'],
                userConfigKey='logUsePcName',
                botHash=event.bot_info.hash,
            )
            if log_use_pc_name and funcType == 'recv':
                try:
                    tmp_pcHash = OlivaDiceCore.pcCard.getPcHash(tmp_id, event.platform['platform'])
                    tmp_pc_name = OlivaDiceCore.pcCard.pcCardDataGetSelectionKey(tmp_pcHash, hagId=tmp_hagID)
                    if tmp_pc_name:
                        tmp_name = tmp_pc_name
                except Exception:
                    pass

            log_dict = {
                'time': int(time.mktime(time.localtime())),
                'type': funcType,
                'message_id': message_id,
                'message_ref_idx': message_ref_idx,
                'deleted': False,
                'dect': {
                    'host_id': host_id,
                    'group_id': group_id,
                    'user_id': user_id,
                },
                'sender': {'id': tmp_id, 'name': safe_text(tmp_name)},
                'message': safe_text(message),
            }
            log_name_dict = (
                OlivaDiceCore.userConfig.getUserConfigByKey(
                    userId=tmp_hagID,
                    userType='group',
                    platform=event.platform['platform'],
                    userConfigKey='logNameDict',
                    botHash=event.bot_info.hash,
                )
                or {}
            )
            tmp_log_uuid = log_name_dict.get(active_log_name, str(uuid.uuid4()))
            tmp_logName = f'log_{tmp_log_uuid}_{active_log_name}'
            dataPath = OlivaDiceLogger.data.dataPath
            dataLogPath = OlivaDiceLogger.data.dataLogPath
            dataLogFile = '%s%s/%s.olivadicelog' % (dataPath, dataLogPath, tmp_logName)

            with ordered_log_entry(dataLogFile, entry):
                # 合并转发转写: 群开启logForward开关时, 把合并转发记录转成正常的人物和消息写入
                tmp_log_dict_list = [log_dict]
                if funcType == 'recv' and len(extract_forward_id_list(message)) > 0:
                    log_forward = OlivaDiceCore.userConfig.getUserConfigByKey(
                        userId=tmp_hagID,
                        userType='group',
                        platform=event.platform['platform'],
                        userConfigKey='logForward',
                        botHash=event.bot_info.hash,
                    )
                    if log_forward:
                        tmp_entry_list = []
                        tmp_failed_forward_list = []
                        # 一条消息中的多个转发共用预算，避免超时逐个累加。
                        tmp_forward_deadline = time.monotonic() + gLoggerForwardFetchTimeout
                        for tmp_forward_id in extract_forward_id_list(message):
                            tmp_node_list = get_forward_node_list(event, tmp_forward_id, tmp_forward_deadline)
                            tmp_entry_list_this = decode_forward_nodes(tmp_node_list)
                            # 拉取失败或存在未解码节点时, 该转发保留原始CQ码兜底
                            if (
                                len(tmp_entry_list_this) == 0
                                or len(tmp_entry_list_this) < count_forward_nodes(tmp_node_list)
                            ):
                                tmp_failed_forward_list.append(tmp_forward_id)
                            tmp_entry_list.extend(tmp_entry_list_this)
                        if len(tmp_entry_list) > 0:
                            tmp_log_dict_list = []
                            # 仅保留非转发文本与未解码转发的原始CQ码, 避免内容静默丢失
                            tmp_fallback_message = remove_forward_code(message, tmp_failed_forward_list)
                            tmp_fallback_message = tmp_fallback_message.strip()
                            if tmp_fallback_message != '':
                                tmp_log_dict_list.append(
                                    {
                                        'time': log_dict['time'],
                                        'type': funcType,
                                        'message_id': message_id,
                                        'message_ref_idx': message_ref_idx,
                                        'deleted': False,
                                        'dect': log_dict['dect'],
                                        'sender': log_dict['sender'],
                                        'message': safe_text(tmp_fallback_message),
                                    }
                                )
                            for tmp_entry in tmp_entry_list:
                                tmp_entry_time = tmp_entry['time']
                                if tmp_entry_time is None:
                                    tmp_entry_time = int(time.mktime(time.localtime()))
                                tmp_entry_sender = {
                                    'id': tmp_entry['user_id'],
                                    'name': tmp_entry['name'],
                                }
                                if 'source_user_id' in tmp_entry:
                                    tmp_entry_sender['id_type'] = 'forward_virtual'
                                    tmp_entry_sender['source_id'] = tmp_entry['source_user_id']
                                tmp_log_dict_list.append(
                                    {
                                        'time': tmp_entry_time,
                                        'type': 'recv',
                                        # 继承原消息标识, 保证引用功能可用且撤回可覆盖转写内容
                                        'message_id': message_id,
                                        'message_ref_idx': message_ref_idx,
                                        'deleted': False,
                                        'dect': {
                                            'host_id': host_id,
                                            'group_id': group_id,
                                            'user_id': tmp_entry['user_id'],
                                        },
                                        'sender': tmp_entry_sender,
                                        'message': tmp_entry['message'],
                                    }
                                )
                for tmp_log_dict_this in tmp_log_dict_list:
                    write_log_entry(dataLogFile, tmp_log_dict_this)
    pass


def init_log_file(logName):
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    dataLogFile = '%s%s/%s.olivadicelog' % (dataPath, dataLogPath, logName)
    try:
        with get_logger_io_lock(dataLogFile):
            # 如果文件不存在,创建并添加初始的duration记录
            if not os.path.exists(dataLogFile):
                total_record = {'type': 'log_total_duration', 'total_time': 0}
                atomic_write_text(dataLogFile, json.dumps(total_record, ensure_ascii=False) + '\n')
            else:
                # 文件已存在,检查是否有duration记录
                has_duration = False
                with open(dataLogFile, 'r', encoding='utf-8') as f:
                    existing_content = f.read()
                for line in existing_content.splitlines():
                    try:
                        log_entry = json.loads(line.strip())
                        if isinstance(log_entry, dict) and log_entry.get('type') == 'log_total_duration':
                            has_duration = True
                            break
                    except Exception:
                        continue
                # 如果没有duration记录,在开头添加
                if not has_duration:
                    total_record = {'type': 'log_total_duration', 'total_time': 0}
                    atomic_write_text(
                        dataLogFile,
                        json.dumps(total_record, ensure_ascii=False) + '\n' + existing_content,
                    )
    except Exception:
        traceback.print_exc()


def update_log_total_duration(dataLogFile, total_duration):
    """更新olivadicelog文件中的log_total_duration条目"""
    try:
        with get_logger_io_lock(dataLogFile):
            updated_lines = []
            duration_updated = False

            with open(dataLogFile, 'r', encoding='utf-8') as f:
                for line in f:
                    try:
                        log_entry = json.loads(line.strip())
                        if isinstance(log_entry, dict) and log_entry.get('type') == 'log_total_duration':
                            log_entry['total_time'] = total_duration
                            duration_updated = True
                        updated_lines.append(json.dumps(log_entry, ensure_ascii=False) + '\n')
                    except json.JSONDecodeError:
                        updated_lines.append(line)
            # 如果没有找到duration记录,添加一个(理论上不应该发生)
            if not duration_updated:
                total_record = {'type': 'log_total_duration', 'total_time': total_duration}
                updated_lines.insert(0, json.dumps(total_record, ensure_ascii=False) + '\n')
            atomic_write_text(dataLogFile, ''.join(updated_lines))
    except Exception:
        traceback.print_exc()


def read_log_total_time_from_file(log_uuid):
    """
    从 .olivadicelog 文件读取累计时长。
    优先读文件头 log_total_duration 记录的 total_time；
    若 total_time 为 0（从未成功 off），则 fallback 到首条与末条消息的时间差。
    返回 float（秒），文件不存在返回 None。
    """
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    log_dir = dataPath + dataLogPath
    log_files = glob.glob(f'{log_dir}/log_{log_uuid}_*.olivadicelog')
    if not log_files:
        return None
    try:
        total_time = 0
        first_msg_time = None
        last_msg_time = None
        with open(log_files[0], 'r', encoding='utf-8') as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if record.get('type') == 'log_total_duration':
                    total_time = record.get('total_time', 0)
                elif 'time' in record:
                    if first_msg_time is None:
                        first_msg_time = record['time']
                    last_msg_time = record['time']
        # total_time > 0 说明有成功 off 过，累计值可信
        if total_time > 0:
            return total_time
        # total_time == 0：从未成功 off，用首尾时间差近似
        if first_msg_time is not None and last_msg_time is not None:
            return last_msg_time - first_msg_time
        return 0
    except Exception:
        return 0


def releaseLogFile(logName, total_duration=0, temp=False):
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    if temp:
        dataLogFile_1 = '%s%s/%s_temp.trpglog' % (dataPath, dataLogPath, logName)
    else:
        dataLogFile_1 = '%s%s/%s.trpglog' % (dataPath, dataLogPath, logName)
    dataLogFile = '%s%s/%s.olivadicelog' % (dataPath, dataLogPath, logName)
    if not os.path.exists(dataLogFile):
        return False
    tmp_dataLogFile = None
    try:
        # 更新总时长并在同一源文件锁内快照读取，防止并发追加/撤回/重算读到半截内容
        with get_logger_io_lock(dataLogFile):
            update_log_total_duration(dataLogFile, total_duration)
            with open(dataLogFile, 'r', encoding='utf-8', errors='ignore') as dataLogFile_f:
                tmp_dataLogFile = dataLogFile_f.read()
        if tmp_dataLogFile:
            tmp_dataLogFile = tmp_dataLogFile.strip('\n')
            tmp_dataLogFile_list = tmp_dataLogFile.split('\n')
            res_lines = []
            for tmp_dataLogFile_list_this in tmp_dataLogFile_list:
                tmp_dataLog_json = None
                try:
                    tmp_dataLog_json = json.loads(tmp_dataLogFile_list_this)
                except Exception:
                    tmp_dataLog_json = None
                if isinstance(tmp_dataLog_json, dict) and tmp_dataLog_json:
                    # 跳过已删除消息和总时长记录
                    if tmp_dataLog_json.get('deleted', False):
                        continue
                    if tmp_dataLog_json.get('type') == 'log_total_duration':
                        continue
                    tmp_sender = tmp_dataLog_json.get('sender')
                    if not isinstance(tmp_sender, dict) or 'time' not in tmp_dataLog_json:
                        continue
                    tmp_sender_name = str(tmp_sender.get('name', 'N/A'))
                    tmp_sender_id = str(tmp_sender.get('id', -1))
                    res_lines.append(
                        '%s(%s) %s\n%s\n'
                        % (
                            tmp_sender_name,
                            tmp_sender_id,
                            str(time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(tmp_dataLog_json['time']))),
                            str(tmp_dataLog_json.get('message', '')),
                        )
                    )
            res_logFile_str = ''.join(res_lines)
            # 对目标 .trpglog 加每文件锁并原子替换，彻底规避并发生成或上传时的读写竞态
            with get_logger_io_lock(dataLogFile_1):
                atomic_write_text(dataLogFile_1, res_logFile_str)
            return True
    except Exception:
        traceback.print_exc()
        return False
    return False


def uploadLogFile(logName, timeout=60, content=None):
    if content is None:
        dataPath = OlivaDiceLogger.data.dataPath
        dataLogPath = OlivaDiceLogger.data.dataLogPath
        dataLogFile = '%s%s/%s.trpglog' % (dataPath, dataLogPath, logName)
        with get_logger_io_lock(dataLogFile):
            with open(dataLogFile, 'rb') as dataLogFile_f:
                content = dataLogFile_f.read()
    url = OlivaDiceLogger.data.dataLogUpload
    files = {'file': content}
    data = {'name': logName}
    return req.request(
        'POST', url, files=files, data=data, proxies=OlivaDiceCore.webTool.get_system_proxy(),
        timeout=timeout, allow_redirects=False
    )


def get_upload_timeout(bot_hash=None):
    # 优先读 console 注入值；未注入（None）时回落插件模板默认 60 秒。
    value = None
    try:
        value = OlivaDiceCore.console.getConsoleSwitchByHash('logUploadTimeout', bot_hash)
    except Exception:
        value = None
    if value is None:
        template = getattr(OlivaDiceLogger.msgCustom, 'dictConsoleSwitchTemplate', {}) or {}
        value = (template.get('default') or {}).get('defaultLogUploadTimeout', 60)
    try:
        value = float(value)
    except (TypeError, ValueError):
        value = 60.0
    return value if value > 0 else 60.0


def upload_with_retry(logName, timeout=60, attempts=3, max_total_seconds=None):
    """仅 HTTP 200 成功；默认最多尝试 3 次，间隔 1、2 秒，全部失败抛最后一次异常。

    max_total_seconds 限制重试预算；requests 的单次超时不是严格的墙钟截止。
    """
    if timeout is None:
        # console 未配置 logUploadTimeout 时返回 None；None 不能参与总预算比较，按默认 60 秒处理。
        timeout = 60
    deadline = None if max_total_seconds is None else time.monotonic() + max_total_seconds
    dataLogFile = '%s%s/%s.trpglog' % (OlivaDiceLogger.data.dataPath, OlivaDiceLogger.data.dataLogPath, logName)
    with get_logger_io_lock(dataLogFile):
        with open(dataLogFile, 'rb') as dataLogFile_f:
            content = dataLogFile_f.read()

    last_error = None
    for attempt in range(attempts):
        attempt_timeout = timeout
        if deadline is not None:
            attempt_timeout = min(timeout, deadline - time.monotonic())
            if attempt_timeout < 1:
                if last_error is not None:
                    raise last_error
                raise req.exceptions.Timeout('日志上传超出总时长预算')
        try:
            response = uploadLogFile(logName, timeout=attempt_timeout, content=content)
            if response.status_code != 200:
                raise req.exceptions.HTTPError(f'日志上传返回 HTTP {response.status_code}', response=response)
            return response
        except Exception as exc:
            if attempt == attempts - 1:
                raise
            delay = 2 ** attempt
            if deadline is not None and deadline - time.monotonic() - delay < 1:
                raise
            last_error = exc
            time.sleep(delay)


def releaseDir(dir_path):
    if not os.path.exists(dir_path):
        os.makedirs(dir_path)


def get_last_message_id(log_file_path):
    """获取日志文件中最后一个有效的message_id"""
    last_message_id = None
    if os.path.exists(log_file_path):
        try:
            with open(log_file_path, 'r', encoding='utf-8') as f:
                for line in f:
                    try:
                        log_entry = json.loads(line.strip())
                        if not log_entry.get('deleted', False) and 'message_id' in log_entry:
                            # 跳过无消息标识的合成条目(如历史版本写入的合并转发转写记录)
                            if log_entry['message_id'] is not None:
                                last_message_id = log_entry['message_id']
                    except Exception:
                        continue
        except Exception:
            pass
    return last_message_id


def get_last_message_ref_idx(log_file_path):
    """获取最后一条有效日志的 QQ Guild v2 引用索引。"""
    last_message_ref_idx = None
    if os.path.exists(log_file_path):
        try:
            with open(log_file_path, 'r', encoding='utf-8') as f:
                for line in f:
                    try:
                        log_entry = json.loads(line.strip())
                        if (
                            not log_entry.get('deleted', False)
                            and 'message_id' in log_entry
                            and log_entry['message_id'] is not None
                        ):
                            last_message_ref_idx = log_entry.get('message_ref_idx', None)
                    except Exception:
                        continue
        except Exception:
            pass
    return last_message_ref_idx


def write_status_to_file(log_uuid, status_data):
    """将统计数据写入status_uuid.json文件"""
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    status_file = f'{dataPath}{dataLogPath}/status_{log_uuid}.json'
    try:
        with get_logger_io_lock(status_file):
            atomic_write_text(status_file, json.dumps(status_data, ensure_ascii=False, indent=2))
        return True
    except Exception:
        traceback.print_exc()
        return False


def read_status_from_file(log_uuid):
    """从status_uuid.json文件读取统计数据"""
    dataPath = OlivaDiceLogger.data.dataPath
    dataLogPath = OlivaDiceLogger.data.dataLogPath
    status_file = f'{dataPath}{dataLogPath}/status_{log_uuid}.json'
    try:
        if os.path.exists(status_file):
            with get_logger_io_lock(status_file):
                with open(status_file, 'r', encoding='utf-8') as f:
                    return json.load(f)
        return None
    except Exception:
        traceback.print_exc()
        return None


def normalize_log_status_config(raw_value):
    """将群组配置中的 logStatus 规范化为 dict。"""
    if isinstance(raw_value, dict):
        return raw_value
    return {}


def init_log_status(log_uuid, plugin_event, tmp_hagID):
    """初始化新日志的群内统计，避免旧 Core 把检定写入共享默认字典。"""
    _set_log_status(log_uuid, plugin_event, tmp_hagID, None)


def resume_log_status(log_uuid, plugin_event, tmp_hagID, active_status=None):
    # 正在记录的群可能尚未执行 off，文件只包含上一次暂停时的统计。
    # 仅复制当前 UUID；从文件读出的对象已独立，无需再次复制。
    if active_status:
        status = copy.deepcopy(active_status)
    else:
        status = read_status_from_file(log_uuid)
    _set_log_status(log_uuid, plugin_event, tmp_hagID, status)


def _set_log_status(log_uuid, plugin_event, tmp_hagID, status):
    raw_log_status = OlivaDiceCore.userConfig.getUserConfigByKey(
        userId=tmp_hagID,
        userType='group',
        platform=plugin_event.platform['platform'],
        userConfigKey='logStatus',
        botHash=plugin_event.bot_info.hash,
        default=False,
    )
    log_status = normalize_log_status_config(raw_log_status)
    if isinstance(status, dict) and status:
        log_status[log_uuid] = status
    elif log_uuid not in log_status:
        log_status[log_uuid] = {}
    else:
        return
    OlivaDiceCore.userConfig.setUserConfigByKey(
        userId=tmp_hagID,
        userType='group',
        platform=plugin_event.platform['platform'],
        userConfigKey='logStatus',
        userConfigValue=log_status,
        botHash=plugin_event.bot_info.hash,
    )


def persist_log_status(log_uuid, plugin_event, tmp_hagID):
    """持久化日志状态数据到status_uuid.json"""
    raw_log_status = OlivaDiceCore.userConfig.getUserConfigByKey(
        userId=tmp_hagID,
        userType='group',
        platform=plugin_event.platform['platform'],
        userConfigKey='logStatus',
        botHash=plugin_event.bot_info.hash,
        default=False,
    )
    log_status = normalize_log_status_config(raw_log_status)
    if log_uuid in log_status:
        write_status_to_file(log_uuid, log_status[log_uuid])


def clear_log_status(log_uuid, plugin_event, tmp_hagID):
    """清除内存中的日志状态数据"""
    raw_log_status = OlivaDiceCore.userConfig.getUserConfigByKey(
        userId=tmp_hagID,
        userType='group',
        platform=plugin_event.platform['platform'],
        userConfigKey='logStatus',
        botHash=plugin_event.bot_info.hash,
        default=False,
    )
    log_status = normalize_log_status_config(raw_log_status)
    if log_uuid in log_status:
        del log_status[log_uuid]
        OlivaDiceCore.userConfig.setUserConfigByKey(
            userId=tmp_hagID,
            userType='group',
            platform=plugin_event.platform['platform'],
            userConfigKey='logStatus',
            userConfigValue=log_status,
            botHash=plugin_event.bot_info.hash,
        )


def get_log_status(log_uuid, plugin_event, tmp_hagID):
    """获取日志状态数据"""
    raw_log_status = OlivaDiceCore.userConfig.getUserConfigByKey(
        userId=tmp_hagID,
        userType='group',
        platform=plugin_event.platform['platform'],
        userConfigKey='logStatus',
        botHash=plugin_event.bot_info.hash,
        default=False,
    )
    log_status = normalize_log_status_config(raw_log_status)
    if log_uuid in log_status:
        return log_status[log_uuid]

    # 从文件中读取
    return read_status_from_file(log_uuid)


def format_user_stat_data(user_data, bot_hash, dictStrCustom):
    """格式化单个用户的统计数据"""
    if not user_data or '人物卡' not in user_data:
        return None, 0, 0, []

    success_format = dictStrCustom['strLoggerStatSuccessFormat']
    fail_format = dictStrCustom['strLoggerStatFailFormat']
    pc_card_format = dictStrCustom['strLoggerStatPcCardFormat']
    success_label = dictStrCustom['strLoggerStatSuccessLabel']
    fail_label = dictStrCustom['strLoggerStatFailLabel']
    pc_card_separator = dictStrCustom['strLoggerStatPcCardSeparator']

    pc_cards_data = []
    total_success = 0
    total_fail = 0

    for pc_name, pc_data in user_data['人物卡'].items():
        pc_success = sum(pc_data.get('成功', {}).values())
        pc_fail = sum(pc_data.get('失败', {}).values())
        total_success += pc_success
        total_fail += pc_fail

        # 格式化成功列表
        success_str = ''
        success_list = []
        # 不论是否有成功数据，都获取成功列表
        if pc_data.get('成功'):
            for skill, count in pc_data['成功'].items():
                formatted = success_format.replace('{tSkillName}', skill).replace('{tCount}', str(count))
                success_list.append(formatted)
        # 使用分号分隔，最后一个换行
        if len(success_list) > 1:
            success_items = '; '.join(success_list)
        else:
            success_items = success_list[0] if success_list else dictStrCustom['strLoggerStatEmptyText']
        success_str = success_label.replace('{tSuccessItems}', success_items)

        # 格式化失败列表
        fail_str = ''
        fail_list = []
        # 不论是否有失败数据，都获取失败列表
        if pc_data.get('失败'):
            for skill, count in pc_data['失败'].items():
                formatted = fail_format.replace('{tSkillName}', skill).replace('{tCount}', str(count))
                fail_list.append(formatted)
        # 使用分号分隔，最后一个换行
        if len(fail_list) > 1:
            fail_items = '; '.join(fail_list)
        else:
            fail_items = fail_list[0] if fail_list else dictStrCustom['strLoggerStatEmptyText']
        fail_str = fail_label.replace('{tFailItems}', fail_items)

        # 存储人物卡数据
        pc_card_text = (
            pc_card_format
            .replace('{tPcName}', pc_name)
            .replace('{tSuccessList}', success_str)
            .replace('{tFailList}', fail_str)
        )
        pc_cards_data.append({
            'name': pc_name,
            'success_count': pc_success,
            'fail_count': pc_fail,
            'success_text': success_str,
            'fail_text': fail_str,
            'card_text': pc_card_text,
        })

    # 生成默认的格式化文本（向后兼容）
    lines = [card['card_text'] for card in pc_cards_data]
    return pc_card_separator.join(lines), total_success, total_fail, pc_cards_data


def format_all_stat_data(plugin_event, status_data, dictStrCustom):
    """格式化所有用户的统计数据"""
    if not status_data:
        return None, 0, 0, []

    # 获取自定义格式
    user_format = dictStrCustom['strLoggerStatUserFormat']
    user_separator = dictStrCustom['strLoggerStatUserSeparator']

    users_data = []
    total_success = 0
    total_fail = 0

    for user_hash, user_data in status_data.items():
        user_id = user_data['id']
        user_name = OlivaDiceCore.msgReplyModel.get_user_name(plugin_event, user_id)
        user_stat, user_success, user_fail, pc_cards_data = format_user_stat_data(
            user_data, plugin_event.bot_info.hash, dictStrCustom
        )

        if user_stat:
            user_text = user_format.replace('{tUserName}', user_name).replace('{tUserStatData}', user_stat)
            users_data.append({
                'name': user_name,
                'user_id': user_id,
                'success_count': user_success,
                'fail_count': user_fail,
                'stat_text': user_stat,
                'user_text': user_text,
                'pc_cards_data': pc_cards_data,
            })
            total_success += user_success
            total_fail += user_fail

    # 生成默认的格式化文本
    lines = [user['user_text'] for user in users_data]
    return user_separator.join(lines), total_success, total_fail, users_data
