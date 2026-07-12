#!/bin/bash
set -euo pipefail

# Airflow Custom Image Build Script

IMAGE_NAME="${IMAGE_NAME:-custom-airflow}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
DOCKER_REGISTRY="${DOCKER_REGISTRY:-}"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${GREEN}Building Custom Airflow Image${NC}"
echo "Image: ${IMAGE_NAME}:${IMAGE_TAG}"
echo "----------------------------------------"

# Check if Dockerfile exists
if [ ! -f "Dockerfile" ]; then
    echo -e "${RED}Error: Dockerfile not found${NC}"
    exit 1
fi

# Build the image
echo -e "${YELLOW}Building Docker image...${NC}"
docker build \
    --build-arg BUILDKIT_INLINE_CACHE=1 \
    --tag "${IMAGE_NAME}:${IMAGE_TAG}" \
    --tag "${IMAGE_NAME}:latest" \
    .

if [ $? -eq 0 ]; then
    echo -e "${GREEN}✓ Build successful${NC}"
else
    echo -e "${RED}✗ Build failed${NC}"
    exit 1
fi

# Show image size
echo -e "\n${YELLOW}Image details:${NC}"
docker images "${IMAGE_NAME}:${IMAGE_TAG}" --format "table {{.Repository}}\t{{.Tag}}\t{{.Size}}"

# Tag for registry if specified
if [ -n "${DOCKER_REGISTRY}" ]; then
    echo -e "\n${YELLOW}Tagging for registry: ${DOCKER_REGISTRY}${NC}"
    docker tag "${IMAGE_NAME}:${IMAGE_TAG}" "${DOCKER_REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG}"
    docker tag "${IMAGE_NAME}:${IMAGE_TAG}" "${DOCKER_REGISTRY}/${IMAGE_NAME}:latest"

    echo -e "${GREEN}✓ Tagged for registry${NC}"

    # Ask if user wants to push
    read -p "Do you want to push to registry? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        echo -e "${YELLOW}Pushing to registry...${NC}"
        docker push "${DOCKER_REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG}"
        docker push "${DOCKER_REGISTRY}/${IMAGE_NAME}:latest"
        echo -e "${GREEN}✓ Push successful${NC}"
    fi
fi

# Load to kind cluster if kind is available
if command -v kind &> /dev/null; then
    read -p "Do you want to load image to kind cluster? (y/N) " -n 1 -r
    echo
    if [[ $REPLY =~ ^[Yy]$ ]]; then
        echo -e "${YELLOW}Loading image to kind cluster...${NC}"
        kind load docker-image "${IMAGE_NAME}:${IMAGE_TAG}"
        echo -e "${GREEN}✓ Image loaded to kind${NC}"
    fi
fi

echo -e "\n${GREEN}Done!${NC}"
echo -e "To use this image, set in your Helm values or docker-compose:"
echo -e "  image:"
echo -e "    repository: ${IMAGE_NAME}"
echo -e "    tag: ${IMAGE_TAG}"
