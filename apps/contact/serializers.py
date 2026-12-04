import re

from rest_framework import serializers
from .models import ContactMessage, NewsletterSubscriber


class ContactMessageSerializer(serializers.ModelSerializer):
    # Required here (we reply by call / WhatsApp); blank only on old rows.
    phone = serializers.CharField(max_length=30)

    class Meta:
        model = ContactMessage
        fields = ("name", "phone", "email", "subject", "message")

    def validate_phone(self, value):
        digits = re.sub(r"[\s-]", "", value)
        match = re.fullmatch(r"(?:\+?88)?(01[3-9]\d{8})", digits)
        if not match:
            raise serializers.ValidationError("Enter a valid Bangladeshi mobile number (01XXXXXXXXX).")
        return match.group(1)


class NewsletterSubscribeSerializer(serializers.Serializer):
    email = serializers.EmailField()

    def validate_email(self, value):
        sub, created = NewsletterSubscriber.objects.get_or_create(
            email=value, defaults={"is_active": True}
        )
        if not created and sub.is_active:
            raise serializers.ValidationError("This email is already subscribed.")
        return value


class NewsletterUnsubscribeSerializer(serializers.Serializer):
    email = serializers.EmailField()
