from django.urls import path

from . import views

urlpatterns = [
    path("home/", views.HomeView.as_view(), name="catalog-home"),
    path("recommendations/", views.RecommendationsView.as_view(), name="catalog-recommendations"),
    path("categories/", views.CategoryListView.as_view(), name="catalog-categories"),
    path("banners/", views.BannerListView.as_view(), name="catalog-banners"),
    path("series/", views.SeriesListView.as_view(), name="catalog-series"),
    path("series/<slug:slug>/", views.SeriesDetailView.as_view(), name="catalog-series-detail"),
    path("episodes/<int:pk>/play/", views.EpisodePlayView.as_view(), name="catalog-episode-play"),
    path("episodes/<int:pk>/view/", views.EpisodeViewCountView.as_view(), name="catalog-episode-view"),
]
