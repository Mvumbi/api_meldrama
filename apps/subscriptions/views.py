from rest_framework import generics, permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Plan
from .serializers import PlanSerializer
from .services import subscription_status


class PlanListView(generics.ListAPIView):
    """Offres proposées (prix réglables depuis l'admin). Accessible sans compte."""

    serializer_class = PlanSerializer
    permission_classes = [permissions.AllowAny]
    pagination_class = None

    def get_queryset(self):
        return Plan.objects.filter(is_active=True)


class MySubscriptionView(APIView):
    def get(self, request):
        return Response(subscription_status(request.user))
