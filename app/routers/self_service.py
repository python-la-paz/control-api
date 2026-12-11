import logging
from datetime import date, datetime
from urllib.parse import quote

import requests
from bson.errors import InvalidId
from fastapi import APIRouter, BackgroundTasks, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from app.core.configuration import APP_USERS_API_TOKEN, APP_USERS_API_URL
from app.models.control import ControlInDB
from app.models.gift import SelfServiceGift
from app.models.participant import (
    ParticipantInDB,
    SelfServiceCheckRequest,
    SelfServiceParticipant,
    SelfServiceRedeem,
    SelfServiceRedeemRequest,
    SelfServiceRegisterRequest,
    SelfServiceResult,
)
from app.models.point import PointInDB
from app.models.product import ProductInDB
from app.services.control import ControlService
from app.services.gift import GiftService
from app.services.location import LocationService
from app.services.participant import (
    ParticipantService,
    participant_from_registration_data,
)
from app.services.point import PointService
from app.services.presentation import PresentationService
from app.services.presentation_checkpoint_link import PresentationCheckpointLinkService
from app.services.product import ProductService
from app.services.redemption import (
    RedemptionError,
    redeem_reward,
    redeem_virtual_gift,
    send_redeem_email,
)
from app.utils.control_code_generator import generate_name
from app.utils.mailer import download_image_as_data_uri
from app.utils.qr_generator import qr_to_base64

router = APIRouter()
logger = logging.getLogger(__name__)


async def _get_discount_code_image(
    product: ProductInDB,
    discount_code: str | None,
) -> str | None:
    image_url = next(
        (
            code.image.strip()
            for code in product.discount_codes
            if code.code == discount_code and code.image and code.image.strip()
        ),
        None,
    )
    if image_url is None:
        return None
    return await run_in_threadpool(download_image_as_data_uri, image_url)


@router.post("/registration", response_model=SelfServiceParticipant)
async def self_service_registration(register: SelfServiceRegisterRequest):
    ci = register.ci.strip()
    birthday = register.birthday
    birthday_datetime = datetime(birthday.year, birthday.month, birthday.day)
    if not ci:
        return HTMLResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content="CI is required",
        )
    find = ParticipantService.get_by_ci_and_birthday(ci=ci, birthday=birthday_datetime)
    if find is None:
        if ParticipantService.get_by_control_ci(ci) is not None:
            return HTMLResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content="Participant not found or CI and birthday do not match",
            )
        headers = {
            "Authorization": APP_USERS_API_TOKEN,
            "Content-Type": "application/json",
        }
        try:
            response = await run_in_threadpool(
                requests.post,
                f"{APP_USERS_API_URL}/{quote(ci, safe='')}",
                headers=headers,
                timeout=15,
            )
        except requests.RequestException:
            logger.exception("Event registration service request failed")
            return HTMLResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content="Participant not found or CI and birthday do not match.",
            )
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return HTMLResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content="Participant not found or CI and birthday do not match",
            )
        if response.status_code != status.HTTP_200_OK:
            logger.error(
                "Event registration service returned status %s",
                response.status_code,
            )
            return HTMLResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content="Event registration service unavailable",
            )
        try:
            data = response.json()
            remote_birthday = date.fromisoformat(data["birthday"].split("T")[0])
            remote_ci = data["dni"]
        except (KeyError, TypeError, ValueError, AttributeError):
            logger.exception("Invalid response from event registration service")
            return HTMLResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content="Invalid response from event registration service",
            )
        if remote_ci != ci or remote_birthday != birthday:
            return HTMLResponse(
                status_code=status.HTTP_404_NOT_FOUND,
                content="Participant not found or CI and birthday do not match",
            )
        try:
            find = participant_from_registration_data(data)
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            InvalidId,
            ValidationError,
        ):
            logger.exception("Invalid participant data from event registration service")
            return HTMLResponse(
                status_code=status.HTTP_502_BAD_GATEWAY,
                content="Invalid response from event registration service",
            )
        ParticipantService.insert_many([find], delete_id=False)
    if find.control_code or find.registration:
        control_code = find.control_code
    else:
        if find.id is None:
            logger.error("Cannot register participant without an ID")
            return HTMLResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content="Failed to finish registration",
            )
        exist = False
        control_code = ""
        while not exist:
            control_code = generate_name()
            exist = not ParticipantService.exist_control_code(control_code)
        finish = ParticipantService.finish_registration(find.id, control_code)
        if not finish:
            return HTMLResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content="Failed to finish registration",
            )
    qr_image = qr_to_base64(control_code)
    participant = SelfServiceParticipant(
        control_code=control_code,
        qr_code=qr_image,
    )
    return participant


@router.get("/check/{code}", response_model=SelfServiceResult)
async def self_service_participation(code: str):
    code = code.strip()
    find = PresentationCheckpointLinkService.get_by_code(code)
    if find is None:
        return HTMLResponse(
            "Presentation not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not find.active:
        return HTMLResponse(
            "Presentation not active",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    now = datetime.utcnow()
    if not find.start_duration or not find.end_duration:
        return HTMLResponse(
            "Presentation duration undefined",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not (find.start_duration <= now <= find.end_duration):
        return HTMLResponse(
            "Presentation not within active duration",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return SelfServiceResult(
        control_code="",
        message="Presentation active",
    )


@router.post("/check/{code}", response_model=SelfServiceResult)
async def self_service_participation_register(
    code: str,
    checks: SelfServiceCheckRequest,
):
    control_code = checks.control_code.strip()
    code = code.strip()
    if not control_code:
        return HTMLResponse(
            "Control code is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    find = PresentationCheckpointLinkService.get_by_code(code)
    if find is None:
        return HTMLResponse(
            "Presentation not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not find.active:
        return HTMLResponse(
            "Presentation not active",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    now = datetime.utcnow()
    if not find.start_duration or not find.end_duration:
        return HTMLResponse(
            "Presentation duration undefined",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not (find.start_duration <= now <= find.end_duration):
        return HTMLResponse(
            "Presentation not within active duration",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    participant = ParticipantService.get_by_control_code(control_code)
    if participant is None:
        return HTMLResponse(
            "Participant not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not participant:
        return HTMLResponse(
            "Participants with same control code found",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    presentation = PresentationService.get(find.presentation)
    if presentation is None:
        return HTMLResponse(
            "Presentation not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    location = LocationService.get(presentation.location)
    if location is None:
        return HTMLResponse(
            "Location not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )

    if PointService.exist_by_participant_and_checkpoint(control_code, find.id):
        return HTMLResponse(
            "Checkpoint already registered",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    user_control = "self_service"
    in_and_outs = ControlService.count_in_and_outs(control_code, presentation.location)
    if in_and_outs > 0:
        current_check_in = ControlService.get_latest_check_in(
            control_code,
            presentation.location,
        )
        if (
            current_check_in is not None
            and current_check_in.presentation != presentation.id
        ):
            check_out = ControlInDB(
                participant_control_code=control_code,
                location=presentation.location,
                location_name=location.name,
                presentation=current_check_in.presentation,
                control="out",
                date=datetime.now(),
                user_control=user_control,
            )
            check_out.username_insert = user_control
            ControlService.insert(check_out)
            in_and_outs -= 1

    if in_and_outs <= 0:
        if ControlService.count_in_and_outs_global(control_code) > 0:
            return HTMLResponse(
                content=(
                    "You are still checked in at another location. "
                    "Register your check-out there before joining this presentation. "
                    "This checkpoint was not registered and no points were awarded."
                ),
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        check_in = ControlInDB(
            participant_control_code=control_code,
            location=presentation.location,
            location_name=location.name,
            presentation=presentation.id,
            control="in",
            date=datetime.now(),
            user_control=user_control,
        )
        check_in.username_insert = user_control
        ControlService.insert(check_in)

    ParticipantService.add_points(participant.id, find.points)
    point = PointInDB(
        participant_control_code=control_code,
        presentation=presentation.id,
        points=find.points,
        date=datetime.now(),
        user_control=user_control,
        checkpoint_link=find.id,
    )
    point.username_insert = user_control
    PointService.insert(point)

    if find.checkpoint >= presentation.attendance_checkpoints:
        check_out = ControlInDB(
            participant_control_code=control_code,
            location=presentation.location,
            location_name=location.name,
            presentation=presentation.id,
            control="out",
            date=datetime.now(),
            user_control=user_control,
        )
        check_out.username_insert = user_control
        ControlService.insert(check_out)

    return SelfServiceResult(
        control_code=control_code,
        message="Checkpoint registered",
        points=find.points,
    )


@router.post("/points", response_model=SelfServiceResult)
async def self_service_points(points_request: SelfServiceCheckRequest):
    control_code = points_request.control_code.strip()
    if not control_code:
        return HTMLResponse(
            content="Control code is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    participant = ParticipantService.get_by_control_code(control_code)
    if participant is None:
        return HTMLResponse(
            content="Participant not found",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if not isinstance(participant, ParticipantInDB):
        return HTMLResponse(
            content="Participants with same control code found",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return SelfServiceResult(
        control_code=control_code,
        message="Current participant points",
        points=participant.points,
    )


def _get_self_service_participant(
    control_code: str,
    ci: str,
) -> ParticipantInDB | HTMLResponse:
    participant = ParticipantService.get_by_control_code(control_code)
    # Same message for unknown code and CI mismatch to avoid leaking valid codes
    if not isinstance(participant, ParticipantInDB) or participant.ci != ci:
        return HTMLResponse(
            content="Participant not found",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return participant


@router.get("/rewards", response_model=list[SelfServiceGift])
async def self_service_rewards():
    return GiftService.get_all_virtual()


@router.post("/redeem/reward", response_model=SelfServiceRedeem)
async def self_service_redeem_reward(
    redeem_request: SelfServiceRedeemRequest,
    background_tasks: BackgroundTasks,
):
    control_code = redeem_request.control_code.strip()
    ci = redeem_request.ci.strip()
    gift_id = redeem_request.gift
    if not control_code:
        return HTMLResponse(
            content="Control code is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not ci:
        return HTMLResponse(
            content="CI is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    participant = _get_self_service_participant(control_code, ci)
    if isinstance(participant, HTMLResponse):
        return participant
    try:
        redeem, product = redeem_reward(
            participant,
            gift_id,
            "self_service",
            virtual=True,
        )
    except RedemptionError as error:
        return HTMLResponse(
            content=error.message,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    background_tasks.add_task(
        send_redeem_email,
        participant,
        product,
        redeem.discount_code,
        redeem.download_url,
    )
    return SelfServiceRedeem(
        control_code=control_code,
        message="Reward redeemed",
        product_name=product.name,
        discount_code=redeem.discount_code,
        image=await _get_discount_code_image(product, redeem.discount_code),
        download_url=redeem.download_url,
    )


@router.get("/redeem/gift", response_model=SelfServiceResult)
async def self_service_check_redeem_gift():
    if ProductService.get_virtual_meal() is None:
        return HTMLResponse(
            content="Virtual Gift not available or out of stock",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return SelfServiceResult(
        control_code="",
        message="Virtual Gift available",
    )


@router.post("/redeem/gift", response_model=SelfServiceRedeem)
async def self_service_redeem_gift(
    redeem_request: SelfServiceRedeemRequest,
    background_tasks: BackgroundTasks,
):
    control_code = redeem_request.control_code.strip()
    ci = redeem_request.ci.strip()
    if not control_code:
        return HTMLResponse(
            content="Control code is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    if not ci:
        return HTMLResponse(
            content="CI is required",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    participant = _get_self_service_participant(control_code, ci)
    if isinstance(participant, HTMLResponse):
        return participant
    try:
        redeem, product = redeem_virtual_gift(participant, "self_service")
    except RedemptionError as error:
        return HTMLResponse(
            content=error.message,
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    background_tasks.add_task(
        send_redeem_email,
        participant,
        product,
        redeem.discount_code,
        redeem.download_url,
    )
    return SelfServiceRedeem(
        control_code=control_code,
        message="Gift redeemed",
        product_name=product.name,
        discount_code=redeem.discount_code,
        image=await _get_discount_code_image(product, redeem.discount_code),
        download_url=redeem.download_url,
    )
