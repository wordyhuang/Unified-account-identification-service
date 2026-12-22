from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from common.response import api_response
from common.errors import ErrorCode


class PermissionMiddleware(MiddlewareMixin):
    # 这些资源路径段之后的下一段为资源标识（数字 ID 或字符串编码），模板化时统一归一为 :id
    RESOURCE_SEGMENTS = {"user-groups"}

    def process_request(self, request):
        if not request.path.startswith("/api/v1/open/"):
            return None
        if request.method == "OPTIONS":
            return None

        app = getattr(request, "app", None)
        if app is None:
            return None

        path = request.path
        method = request.method
        path_template = self._path_to_template(path)

        from apps.rbac.models import AppRoleBinding

        has_perm = AppRoleBinding.objects.filter(
            app=app,
            role__permissions__method=method,
            role__permissions__path=path_template,
        ).exists()

        if not has_perm:
            return JsonResponse(
                api_response(ErrorCode.NO_API_PERMISSION), status=403
            )
        return None

    def _path_to_template(self, path):
        parts = path.strip("/").split("/")
        cleaned = []
        for index, part in enumerate(parts):
            parent = parts[index - 1] if index > 0 else ""
            if part.isdigit() or parent in self.RESOURCE_SEGMENTS:
                cleaned.append(":id")
            else:
                cleaned.append(part)
        return "/" + "/".join(cleaned)
