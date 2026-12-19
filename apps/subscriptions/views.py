from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import Plan, PricingSettings
from .pricing import plans_payload
from .services import subscription_status


class PlanListView(APIView):
    """Offres proposées, prix en dollars avec le montant débité en F CFA (XAF = XOF). Accessible sans compte."""

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        pricing = PricingSettings.load()
        return Response(plans_payload(Plan.objects.filter(is_active=True), pricing))


class MySubscriptionView(APIView):
    def get(self, request):
        return Response(subscription_status(request.user))
