from dishka_faststream import FromDishka, inject
from faststream.kafka import KafkaRouter

from app.chats.config import chat_config
from app.chats.services.delivery_router import ChatDeliveryRouter
from app.core.consumers.event import DictEventDTO

router = KafkaRouter()



@router.subscriber(
    chat_config.CHAT_TOPIC,
    group_id=chat_config.DELIVERY_ROUTER_GROUP_ID,
)
@inject
async def route_chat_delivery_event(
    event: DictEventDTO,
    delivery_router: FromDishka[ChatDeliveryRouter],
) -> None:
    await delivery_router.route_broker_message(event)
