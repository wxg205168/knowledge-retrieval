import json
import time
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Union, Any, Dict, List, Optional, Callable, Set

import redis
from pydantic import BaseModel
from redis import Redis
from redis.cluster import RedisCluster, ClusterNode
from redis.backoff import ExponentialBackoff
from redis.retry import Retry
from redis.exceptions import RedisClusterException
from commons.annotations import singleton
from commons.confs import Configer, DefaultConfigerInitializer


class RedisType(Enum):
    REDIS_SINGLE="single"   # 单一实例
    REDIS_CLUSTER="cluster" # 集群实例

class __BaseRedisBuilder:
    '''
    Redis 工厂，支持单一实例和集群连接
    '''
    def __init__(self, settings: dict = None):
        self.settings = settings if settings is not None else {}
        self._type = settings.get("type", RedisType.REDIS_SINGLE.value)
        assert self._type in [RedisType.REDIS_SINGLE.value, RedisType.REDIS_CLUSTER.value], f"redis类型未设置，必须是{RedisType.REDIS_SINGLE.value}/{RedisType.REDIS_CLUSTER.value}之一"
        if self._type==RedisType.REDIS_SINGLE.value:
            self._single_instance: Optional[Redis] = None
        elif self._type==RedisType.REDIS_CLUSTER.value:
            self._cluster_instance: Optional[RedisCluster] = None

    def convert_cluster_ndoes(self, nodes_dict_list:List[Dict[str, Any]])->List[ClusterNode]:
        result:List[ClusterNode] = []
        for item in nodes_dict_list:
            assert "host" in item, "redis集群配置无效，缺少host"
            assert "port" in item, "redis集群配置无效，缺少port"
            cluster_node: ClusterNode = ClusterNode(host=item['host'], port=item['port'])
            result.append(cluster_node)
        return result

    def get_decode_response(self) -> bool:
        return False

    def get_cluster_decode_response(self) -> bool:
        return True

    @property
    def instance(self) -> Union[Redis, RedisCluster]:
        """
        获取单一 Redis 实例连接。
        如果配置了集群节点，此方法将不会使用集群，而是尝试连接为单一实例。
        :return: Redis 连接实例
        """
        if self._type==RedisType.REDIS_SINGLE.value:
            if not self._single_instance:
                self._single_instance=self.create_single_instance(settings=self.settings)
            return self._single_instance
        elif self._type==RedisType.REDIS_CLUSTER.value:
            if not self._cluster_instance:
                self._cluster_instance=self.create_cluster_instance(settings=self.settings)
            return self._cluster_instance
        else:
            raise Exception(f"不支持的redis类型[{self._type}]，必须是{RedisType.REDIS_SINGLE.value}/{RedisType.REDIS_CLUSTER.value}之一")

    def create_instance(self, settings: Dict[str, Any] = None) -> Union[Redis, RedisCluster]:
        """
        自动创建redis实例，适配单一实例和集群实例。
        """
        r_type:str=settings.get("type", RedisType.REDIS_SINGLE.value)
        if r_type==RedisType.REDIS_SINGLE.value:
            ret=self.create_single_instance(settings=settings)
            return ret
        elif r_type==RedisType.REDIS_CLUSTER.value:
            ret=self.create_cluster_instance(settings=settings)
            return ret
        else:
            raise Exception(f"不支持的redis类型[{self._type}]，必须是{RedisType.REDIS_SINGLE.value}/{RedisType.REDIS_CLUSTER.value}之一")

    def create_single_instance(self, settings:Dict[str, Any]={})->Redis:
        assert "host" in settings, f"redis设置里缺少host定义"
        assert "port" in settings, f"redis设置里缺少port定义"
        assert "db" in settings, f"redis设置里缺少db定义"
        host = settings.get("host")
        port = settings.get("port")
        db = settings.get("db")
        password = settings.get("password")
        common_args = {
            "host": host,
            "port": port,
            "db": db if db is not None else 0,  # Default to DB 0 if not specified
            "decode_responses": self.get_decode_response(),
            "encoding": 'utf-8',
            "encoding_errors": 'strict'
        }
        if password:
            common_args["password"] = password

        result = redis.StrictRedis(**common_args)
        return result

    def create_cluster_instance(self, settings: Dict[str, Any])->RedisCluster:
        """
        创建 Redis 集群连接实例。
        :param settings: 集群节点配置列表
        :return: RedisCluster 连接实例
        """
        cluster_nodes:List[ClusterNode] = self.convert_cluster_ndoes(settings["cluster_nodes"])
        assert cluster_nodes, "redis集群配置无效，无法获取集群节点列表"
        cluster_password:str=settings.get("cluster_password", "")
        cluster_timeout:int=settings.get("cluster_timeout", 6000)
        cluster_max_connections = settings.get("cluster_max_connections", 10)
        retry = Retry(ExponentialBackoff(), 3)
        try:
            result:Optional[RedisCluster] = RedisCluster(
                startup_nodes=cluster_nodes,
                decode_responses=self.get_cluster_decode_response(),
                skip_full_coverage_check=False,  # Generally keep False for production
                max_connections=cluster_max_connections,
                timeout=cluster_timeout,
                retry=retry,
                password=settings.get("cluster_password") if cluster_password else None  # Pass password if available
            )
            result.ping()
        except RedisClusterException as e:
            print(f"Failed to connect to Redis Cluster: {e}")
            raise  # Re-raise to signal connection issue
        except Exception as e:
            print(f"An unexpected error occurred during Redis Cluster connection: {e}")
            raise e # Re-raise for other errors
        return result

    def expire_key(self, name, expireSec: int)->Union[Redis, RedisCluster]:
        """
        设置键的过期时间。此方法需要判断当前使用的是单一实例还是集群实例。
        默认对单实例生效。如果要对集群生效，需要使用 cluster_instance。
        """
        if expireSec > 0:
            self.instance.expire(name, expireSec)
        return self.instance

    def is_key_exists(self, pattern: str) -> bool:
        """
        检查键是否存在。此方法需要判断当前使用的是单一实例还是集群实例。
        注意：SCAN 在集群模式下行为可能不同，通常建议避免在集群中使用 SCAN 遍历所有键。
        如果需要检查特定键，直接使用 EXISTS。
        """
        if self._type==RedisType.REDIS_SINGLE.value:
            cursor = 0
            while True:
                cursor, keys = self.instance.scan(cursor=cursor, match=pattern)
                if keys:
                    return True
                if cursor == 0:
                    break
            return False
        elif self._type==RedisType.REDIS_CLUSTER.value:
            # In a cluster, SCAN is typically node-specific.
            # To check if a specific key exists, use .exists() directly on the key.
            # If 'pattern' implies a glob-style search across the entire cluster,
            # this would be very inefficient and is not directly supported across all nodes easily.
            # For a single key existence check in a cluster:
            return self._cluster_instance.exists(pattern)
        return False  # Neither instance nor cluster is initialized


@singleton
class RedisBuilder(__BaseRedisBuilder):
    """
    用于非字符串数据的 Redis 连接构建器（例如，需要手动编码/解码）
    """
    pass

@singleton
class StrRedisBuilder(__BaseRedisBuilder):
    """
    用于字符串数据的 Redis 连接构建器（自动解码响应）
    """
    def get_decode_response(self) -> bool:
        return True

    def get_cluster_decode_response(self) -> bool:
        return True

class StreamMessage(BaseModel):
    message_id: str
    message_data: Dict[str, Any]


class StreamMessages(BaseModel):
    stream_name: str
    messages: List[StreamMessage]

class RedisStreamManager:
    def __init__(self, stream_name: str, client: Union[Redis, RedisCluster], timeout: int = 2, max_length: int = 100000):
        self.redis = client
        self.stream_name = stream_name
        self.timeout = timeout
        self.max_length = max_length

        # 确保流存在并设置最大长度
        self.redis.xtrim(self.stream_name, maxlen=self.max_length, approximate=False)

    def add(self, message_data: Dict[str, str]) -> str:
        """添加消息到流中"""
        return self.redis.xadd(self.stream_name, message_data, maxlen=self.max_length)

    def ensure_group(self, group_name: str):
        """确保消费者组存在，如果不存在则创建"""
        try:
            self.redis.xgroup_create(self.stream_name, group_name, id="0", mkstream=True)
        except redis.exceptions.ResponseError as e:
            # 消费者组可能已经存在，忽略异常
            if "BUSYGROUP Consumer Group name already exists" not in str(e):
                raise e

    def consume(self, group_name: str, consumer_name: str, count: int = 10) -> StreamMessages:
        """从流中消费消息"""
        self.ensure_group(group_name)  # 确保消费者组存在
        raw_messages = self.redis.xreadgroup(
            group_name, consumer_name, {self.stream_name: ">"}, count=count, block=5000
        )

        # 解析 Redis 流消息到 Pydantic 模型
        stream_messages = []
        for _, message_list in raw_messages:
            for message_id, message_data in message_list:
                stream_message = StreamMessage(message_id=message_id, message_data=dict(message_data))
                stream_messages.append(stream_message)

        return StreamMessages(stream_name=self.stream_name, messages=stream_messages)

    def ack(self, group_name: str, message_id: str):
        """确认消息已处理"""
        self.redis.xack(self.stream_name, group_name, message_id)

    def reassign(self, group_name: str, consumer_name: str, message_id: str):
        """根据消息ID使消息重新可分配"""
        self.redis.xclaim(self.stream_name, group_name, consumer_name, min_idle_time=self.timeout * 1000, id=message_id)

    def query_unconfirmed(self, group_name: str) -> StreamMessages:
        """查询未确认的消息"""
        # 查询未确认的消息
        pending = self.redis.xpending(self.stream_name, group_name)

        # 处理返回的未确认消息
        stream_messages = []
        min_id = pending.get("min")
        max_id = pending.get("max")

        # 通过 XRANGE 查询未确认消息的具体内容
        if min_id and max_id:
            message_list = self.redis.xrange(self.stream_name, min_id, max_id)

            for message_id, message_data in message_list:
                stream_message = StreamMessage(message_id=message_id, message_data=dict(message_data))
                stream_messages.append(stream_message)

        return StreamMessages(stream_name=self.stream_name, messages=stream_messages)

    def check_timeout(self, message_id: str) -> bool:
        """检查消息是否超时"""
        message_time = int(message_id.split("-")[0])
        return (time.time() - message_time / 1000) > self.timeout

    def get_all_timeout_messages(self, group_name: str) -> List[str]:
        """获取所有超时的未确认消息ID"""
        pending_messages = self.query_unconfirmed(group_name)
        timeout_messages = []
        for message in pending_messages.get("messages", []):
            message_id = message[0]
            if self.check_timeout(message_id):
                timeout_messages.append(message_id)
        return timeout_messages

    def handle_timeout(self, group_name: str, consumer_name: str):
        """处理超时的未确认消息"""
        timeout_messages = self.get_all_timeout_messages(group_name)
        for message_id in timeout_messages:
            # 重新分配超时的未确认消息
            self.reassign(group_name, consumer_name, message_id)

    def reassign_all_unconfirmed(self, group_name: str, consumer_name: str):
        """将所有未确认的消息恢复到可分配状态"""
        unconfirmed_messages = self.query_unconfirmed(group_name)
        for message in unconfirmed_messages.get("messages", []):
            message_id = message[0]  # 直接使用，不需要解码
            self.reassign(group_name, consumer_name, message_id)

    def query_all(self, start: str = "-", end: str = "+"):
        """查询流中的所有消息"""
        try:
            messages = self.redis.xrange(self.stream_name, min=start, max=end)
            return messages
        except redis.exceptions.ResponseError as e:
            print(f"Error querying all messages: {e}")
            return None

    def pending(self, group_name):
        return self.redis.xpending(self.stream_name, group_name)

@dataclass
class RedisMessageDataEntry:
    consumer_id:str
    partition_name: str
    message_id:str
    message_data:Any

    def __str__(self):
        return f"consumer_id={self.consumer_id}, partition_name={self.partition_name}, message_id={self.message_id}, message_data={self.message_data}"

TStreamConsumeFunc=Callable[[RedisMessageDataEntry], None]

class RedisConsumer:
    """
    基于Redis Stream 消费者，模仿 Kafka 的消费者组行为
    1. 支持分组（对应kafka的分区）
    2. 需要配合定时任务一起使用，如celery或timer，也可以自己循环pull
    3. 每次获取count条新消息，通过事件TStreamConsumeFunc触发
    """
    def __init__(self, redis_instance: Union[Redis, RedisCluster], consumer_id: str, stream_consumer_func: Optional[TStreamConsumeFunc]):
        self.redis_client = redis_instance
        self.consumer_id = consumer_id
        self.stream_consumer_func = stream_consumer_func
        # 为每个消费者创建独立的组名，确保可以独立消费全部消息
        self.partition_name:str=""

    def topic_exists(self, topic: str) -> bool:
        """检查 Redis Stream topic 是否存在"""
        return bool(self.redis_client.exists(topic))

    def ensure_consumer_partition(self, topic: str, start_id:str="0")->str:
        """确保每个消费者有独立的组"""
        self.partition_name = f"partition_{self.consumer_id}"
        try:
            self.redis_client.xgroup_create(name=topic, groupname=self.partition_name, id=start_id, mkstream=True)
            print(f"成功创建分区{self.partition_name}")
        except redis.exceptions.ResponseError as e:
            if 'BUSYGROUP' in str(e):
                # print(f"分区曾经创建过{self.partition_name}")
                pass
            else:
                raise e
        return self.partition_name

    def consume_message(self, topic: str, count: int = 20, timeout_msec: int = 200) -> List[RedisMessageDataEntry]:
        """
        拉取消息并消费，每次拉取 count 条
        """
        assert self.partition_name, "需要先创建分区"
        result: List[RedisMessageDataEntry] = []

        try:
            # 每个消费者组独立消费，从未处理的消息 '>'
            raw_messages:List[List[str]] = self.redis_client.xreadgroup(groupname=self.partition_name, consumername=self.consumer_id, streams={topic: '>'}, count=count, block=timeout_msec)
            if raw_messages:
                for stream_key, message_list in raw_messages:
                    for message_id, message_data in message_list:
                        entry = RedisMessageDataEntry(consumer_id=self.consumer_id, partition_name=self.partition_name, message_id=message_id, message_data=message_data)
                        result.append(entry)
                        # 调用回调
                        if self.stream_consumer_func:
                            self.stream_consumer_func(entry)
                        # 确认消息
                        self.redis_client.xack(topic, self.partition_name, message_id)
            return result
        except Exception as e:
            if "NOGROUP No such key" in str(e):
                return []
            print(f"{self.consumer_id} 消费出错: {e}")
            return []

    def consume(self, topic: str, count: int = 1):
        """
        从消费者组中消费指定数量的消息，只执行一次拉取。
        """
        assert self.partition_name, "需要先创建分区"
        print(f'{self.consumer_id} 正在从主题 "{topic}" 消费...')
        try:
            # 使用 XREADGROUP 命令读取消息，非阻塞模式（block=0）
            # '>' 表示从该消费者组未处理过的最新消息开始读取
            messages:List[List[str]] = self.redis_client.xreadgroup(groupname=self.partition_name, consumername=self.consumer_id, streams={topic: '>'}, count=count, block=0)  # block=0 阻塞，如果没有新消息则立即返回空
            for stream_key, message_list in messages or []:
                for message_id, message_data in message_list:
                    #print(f'-> {self.consumer_id} 收到消息: ID={message_id}')
                    if self.stream_consumer_func is not None: self.stream_consumer_func(RedisMessageDataEntry(consumer_id=self.consumer_id, partition_name=self.partition_name, message_id=message_id, message_data=message_data))

                    self.redis_client.xack(topic, self.partition_name, message_id) # 消息处理完成后，发送 XACK 命令确认
                    #print(f'-> {self.consumer_id} 已确认消息: {message_id}')
                return True
        except redis.exceptions.ConnectionError as e:
            print(f'{self.consumer_id} 连接错误: {e}')
            return False
        except Exception as e:
            if "NOGROUP No such key" in str(e):
                pass
            print(f'{self.consumer_id} 发生未知错误: {e}')
            return False

class RedisProducer:
    """
    基于Redis Stream 生产者，模仿 Kafka 的消费者组行为
    """
    def __init__(self, redis_instance:Union[Redis, RedisCluster], expire_sec:int=60*60*24*7, message_max_length:int=None):
        self.redis_client=redis_instance
        self.topics:Set[str]=set()
        self.expire_sec:int=expire_sec
        self.message_max_length=message_max_length

    def publish_message(self, topic:str, message_data: Dict[str, Union[int, str, float]]):
        """
        向流中发布一条消息。
        """
        try:
            assert isinstance(message_data, Dict), f"执行{RedisProducer.__class__.__name__}.publish_message时传入的message_data必须是可序列化的字典类型"
            assert not any(not isinstance(o, int) and not isinstance(o, str) and not isinstance(o, float) and not isinstance(o, datetime) for o in list(message_data.values())), f"执行{RedisProducer.__class__.__name__}.publish_message时传入的message_data必须是个单层的字典，并且其每个key的值必须是int/str/float之一"
            message_id = self.redis_client.xadd(name=topic, fields=message_data, id='*', maxlen=self.message_max_length, approximate=True)
            if topic not in self.topics:
                if self.expire_sec>1:
                    self.redis_client.expire(topic, self.expire_sec)
                self.topics.add(topic)
            # print(f'发布消息: ID={message_id}, Data={message_data}')
        except redis.exceptions.RedisError as e:
            print(f'发布消息失败: {e}')

if __name__=="__main__":
    REDIS_HOST="127.0.0.1"
    REDIS_PORT=6379
    REDIS_DB=0
    def demo1():
        def redis_single_instance_demo():
            global REDIS_HOST, REDIS_PORT, REDIS_DB
            # 单一 Redis 实例配置
            single_redis_config = {
                "type": "single",
                "host": REDIS_HOST,
                "port": REDIS_PORT,
                "db": REDIS_DB,
                # "password": ''  # Optional
            }
            # Assuming RedisBuilder is properly decorated with @singleton
            redis_builder = RedisBuilder(single_redis_config)
            single_redis_conn = redis_builder.instance

            single_redis_conn.set('my_single_key', 'Hello from single Redis!')
            print(single_redis_conn.get('my_single_key'))

            redis_builder.expire_key('my_single_key', 60)  # Set expiry
            print(redis_builder.is_key_exists('my_single_key'))

        def redis_cluster_instance_demo():
            # Redis 集群配置
            cluster_redis_config = {
                "type": "cluster",
                "cluster_nodes": [
                    {"host": "10.64.13.133", "port": 20101},
                ],
                "cluster_timeout": 6000,  # In milliseconds, will be converted to seconds
                "cluster_max_connections": 10,
                # "password": 'your_cluster_password'  # Optional: if your cluster requires password
            }

            # Assuming StrRedisBuilder is properly decorated with @singleton
            str_redis_cluster_builder = StrRedisBuilder(cluster_redis_config)

            try:
                cluster_conn = str_redis_cluster_builder.instance

                cluster_conn.set('my_cluster_key', 'Hello from Redis Cluster!')
                print(cluster_conn.get('my_cluster_key'))

                str_redis_cluster_builder.expire_key('my_cluster_key', 120)  # Set expiry for cluster key
                print(str_redis_cluster_builder.is_key_exists('my_cluster_key'))  # Checks existence in cluster

            except Exception as e:
                print(f"Error interacting with Redis Cluster: {e}")
                raise e

        print()
        # redis_single_instance_demo()
        # redis_cluster_instance_demo()
        from os import path
        conf_file = f"/data/work/llm/text-2-testcase-projects/dce-agent-server/conf/config-dev.json"
        with open(conf_file, 'r', encoding='utf-8') as f:
            conf: Configer = Configer(json.load(f), DefaultConfigerInitializer())
        RedisBuilder(conf.config['redis'])
        StrRedisBuilder(conf.config['redis'])
        RedisBuilder().instance.set("a", "100")
        t = RedisBuilder().instance.get("a")
        t = StrRedisBuilder().instance.publish("test", "111")
        print(t)

    def consumer_demo1():
        global REDIS_HOST, REDIS_PORT, REDIS_DB
        redis_client = redis.Redis(
            host=REDIS_HOST,
            port=REDIS_PORT,
            db=REDIS_DB,
            decode_responses=True
            # 这里不设置 decode_responses=True，因为 xreadgroup 的返回值是 bytes
            # 在处理时手动解码更稳妥
        )

        def _stream_consumer(entry: RedisMessageDataEntry):
            print(entry)

        # 初始化消费者实例
        consumer_0 = RedisConsumer(redis_instance=redis_client, consumer_id="customer_0", stream_consumer_func=_stream_consumer)
        consumer_0.consume(topic="topic1", partition_name="group1")

        consumer_1 = RedisConsumer(redis_instance=redis_client, consumer_id="customer_1", stream_consumer_func=_stream_consumer)
        consumer_1.consume(topic="topic1", partition_name="group2")

    def producer_demo1():
        global REDIS_HOST, REDIS_PORT, REDIS_DB
        redis_client = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, db=REDIS_DB, decode_responses=True)
        publisher = RedisProducer(redis_instance=redis_client)
        # 发布多条消息以便测试消费者
        for i in range(5):
            data = {'message2': f'hello world {i}', "val": 100, "val2": 100.33}
            # data = {'message2': f'hello world {i}', "val": 100, "val2": 100.33, "val3":[11]}
            publisher.publish_message(topic="topic1", message_data=data)
            time.sleep(1)

    # demo1()
    producer_demo1()
    consumer_demo1()
