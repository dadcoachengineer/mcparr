# The website, served by an unprivileged nginx. Build from this folder:
#   docker build -t mcparr-site site
FROM docker.io/nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY index.html style.css /usr/share/nginx/html/
COPY assets /usr/share/nginx/html/assets

LABEL org.opencontainers.image.source="https://github.com/dadcoachengineer/mcparr" \
      org.opencontainers.image.description="The MCParr website, served by unprivileged nginx" \
      org.opencontainers.image.licenses="MIT"
EXPOSE 8080
