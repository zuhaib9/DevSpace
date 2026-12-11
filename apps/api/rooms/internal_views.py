import uuid
import secrets
from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import permissions, status
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from .models import Room, RoomMembership, RoomSnapshot, Run

User = get_user_model()

class HasInternalServiceToken(permissions.BasePermission):
    """
    Validates the secret service-to-service token.

    Supports:
    - X-Internal-Token header
    - Authorization: Bearer <token>
    """

    def has_permission(self, request: Request, view: APIView) -> bool:
        expected_token = getattr(settings, "INTERNAL_API_TOKEN", None)

        # Fail closed if the server has not been configured securely.
        if (
            not isinstance(expected_token, str)
            or not expected_token.strip()
            or expected_token in {
                "CHANGE_ME",
                "codesync-internal-token-change-in-prod",
            }
        ):
            return False

        supplied_token = request.headers.get("X-Internal-Token")

        if not supplied_token:
            auth_header = request.headers.get("Authorization", "")
            if auth_header.startswith("Bearer "):
                supplied_token = auth_header[len("Bearer "):]

        if not supplied_token:
            return False

        return secrets.compare_digest(supplied_token, expected_token)


class InternalRoomRoleView(APIView):
    """
    GET /internal/rooms/<room_id_or_slug>/role/?user_id=123&viewer_token=abc&editor_token=xyz
    Called by the realtime service to verify a user's role before admitting to WebSocket.
    """

    permission_classes = [HasInternalServiceToken]

    def get(self, request: Request, room_identifier: str) -> Response:
        # Find room by UUID, slug, viewer_token, or editor_token
        room = None
        try:
            val = uuid.UUID(room_identifier)
            room = Room.objects.filter(id=val).first()
        except ValueError:
            pass

        if not room:
            room = Room.objects.filter(slug=room_identifier).first()
        if not room:
            room = Room.objects.filter(viewer_token=room_identifier).first()
        if not room and hasattr(Room, "editor_token"):
            room = Room.objects.filter(editor_token=room_identifier).first()

        if not room:
            raise PermissionDenied(f"Room '{room_identifier}' not found.")

        token = (
            request.query_params.get("editor_token")
            or request.query_params.get("viewer_token")
            or request.query_params.get("invite_token")
            or request.query_params.get("token")
        )
        user_id = request.query_params.get("user_id")

        # 1. If user_id is provided, check if user is the room owner or a member
        if user_id and user_id.isdigit():
            uid = int(user_id)
            user = User.objects.filter(id=uid, is_active=True).first()
            if user:
                if room.owner_id == user.id:
                    return Response(
                        {
                            "room_id": str(room.id),
                            "room_slug": room.slug,
                            "role": RoomMembership.Role.OWNER,
                            "is_guest": False,
                            "user_id": user.id,
                            "username": user.username,
                        },
                        status=status.HTTP_200_OK,
                    )
                membership = room.memberships.filter(user=user).first()
                if membership:
                    return Response(
                        {
                            "room_id": str(room.id),
                            "room_slug": room.slug,
                            "role": membership.role,
                            "is_guest": False,
                            "user_id": user.id,
                            "username": user.username,
                        },
                        status=status.HTTP_200_OK,
                    )

        # 2. Check editor token match (guest collaborator with edit access)
        if hasattr(room, "editor_token") and token and token == room.editor_token:
            return Response(
                {
                    "room_id": str(room.id),
                    "room_slug": room.slug,
                    "role": RoomMembership.Role.EDITOR,
                    "is_guest": True,
                    "user_id": int(user_id) if user_id and user_id.isdigit() else None,
                },
                status=status.HTTP_200_OK,
            )

        # 3. Check viewer token match (anonymous or logged-in guest with view access)
        if token and token == room.viewer_token:
            return Response(
                {
                    "room_id": str(room.id),
                    "room_slug": room.slug,
                    "role": RoomMembership.Role.VIEWER,
                    "is_guest": True,
                    "user_id": int(user_id) if user_id and user_id.isdigit() else None,
                },
                status=status.HTTP_200_OK,
            )

        # 4. If room has no owner (legacy/unowned), default to editor
        if not room.owner_id:
            return Response(
                {
                    "room_id": str(room.id),
                    "room_slug": room.slug,
                    "role": RoomMembership.Role.EDITOR,
                    "is_guest": False,
                    "user_id": int(user_id) if user_id and user_id.isdigit() else None,
                },
                status=status.HTTP_200_OK,
            )

        raise PermissionDenied("Access denied. A valid member account, editor token, or viewer token is required.")


class InternalRoomSnapshotView(APIView):
    """
    GET /internal/rooms/<room_id_or_slug>/snapshot/
    Returns binary Yjs state.

    PUT /internal/rooms/<room_id_or_slug>/snapshot/
    Persists binary Yjs state (debounced by realtime service).
    """

    permission_classes = [HasInternalServiceToken]

    def _get_room(self, room_identifier: str) -> Room:
        try:
            val = uuid.UUID(room_identifier)
            room = Room.objects.filter(id=val).first()
            if room:
                return room
        except ValueError:
            pass
        room = Room.objects.filter(slug=room_identifier).first()
        if not room:
            room = Room.objects.filter(viewer_token=room_identifier).first()
        if not room and hasattr(Room, "editor_token"):
            room = Room.objects.filter(editor_token=room_identifier).first()
        if not room:
            raise PermissionDenied(f"Room '{room_identifier}' not found.")
        return room

    def get(self, request: Request, room_identifier: str) -> HttpResponse:
        room = self._get_room(room_identifier)
        snapshot = getattr(room, "snapshot", None)
        if not snapshot or not snapshot.data:
            return HttpResponse(status=status.HTTP_204_NO_CONTENT)

        response = HttpResponse(bytes(snapshot.data), content_type="application/octet-stream")
        response["Content-Length"] = str(len(snapshot.data))
        response["X-Snapshot-Bytes"] = str(snapshot.size_bytes)
        return response

    def put(self, request: Request, room_identifier: str) -> Response:
        room = self._get_room(room_identifier)
        binary_data = request.body

        max_bytes = getattr(settings, "MAX_DOCUMENT_BYTES", 1048576)
        if len(binary_data) > max_bytes:
            return Response(
                {
                    "error": f"Snapshot size ({len(binary_data)} bytes) exceeds maximum limit of {max_bytes} bytes."
                },
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )

        snapshot, _ = RoomSnapshot.objects.update_or_create(
            room=room,
            defaults={
                "data": binary_data,
                "size_bytes": len(binary_data),
            },
        )

        return Response(
            {
                "room_id": str(room.id),
                "room_slug": room.slug,
                "size_bytes": snapshot.size_bytes,
                "updated_at": snapshot.updated_at.isoformat(),
            },
            status=status.HTTP_200_OK,
        )


class InternalRunCallbackView(APIView):
    """
    PUT /internal/runs/<uuid:run_id>/
    Callback endpoint used by apps/runner to update run status, exit code,
    duration, and execution output, and release the active room lock.
    """

    permission_classes = [HasInternalServiceToken]

    def get(self, request: Request, run_id: uuid.UUID) -> Response:
        run = get_object_or_404(Run, id=run_id)
        from .serializers import RunSerializer
        return Response(RunSerializer(run).data, status=status.HTTP_200_OK)

    def put(self, request: Request, run_id: uuid.UUID) -> Response:
        run = get_object_or_404(Run, id=run_id)

        status_val = request.data.get("status")
        if status_val:
            if status_val not in Run.Status.values:
                return Response(
                    {"error": f"Invalid status: {status_val}. Must be one of: {list(Run.Status.values)}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            run.status = status_val

        if "exit_code" in request.data:
            run.exit_code = request.data.get("exit_code")

        if "duration_ms" in request.data:
            run.duration_ms = request.data.get("duration_ms")

        if "output" in request.data:
            out = str(request.data.get("output") or "")
            max_bytes = 65536
            if len(out) > max_bytes:
                out = out[:max_bytes] + "\n[Output truncated at 64KB]"
            run.output = out

        run.save()

        # If run reached a terminal state, release the room lock in Redis
        if run.status in (
            Run.Status.COMPLETED,
            Run.Status.FAILED,
            Run.Status.TIMEOUT,
            Run.Status.OOM,
        ):
            try:
                import redis
                redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
                client = redis.from_url(redis_url)
                client.delete(f"room:{run.room.slug}:running_lock")
            except Exception:
                pass

        from .serializers import RunSerializer
        return Response(RunSerializer(run).data, status=status.HTTP_200_OK)

