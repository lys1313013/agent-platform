import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useAuthStore } from '@/stores/authStore';
import { Form, Input, Button, Alert, Typography } from 'antd';
import BrandLogo from '@/components/BrandLogo';
import DesktopServerSettings from '@/components/DesktopServerSettings';

const { Title, Text } = Typography;

interface LoginForm {
  username: string;
  password: string;
}

export default function LoginPage() {
  const navigate = useNavigate();
  const passwordChanged = useLocation().state?.passwordChanged === true;
  const { login, isLoading, error, clearError } = useAuthStore();
  const [form] = Form.useForm<LoginForm>();

  const handleSubmit = async (values: LoginForm) => {
    const ok = await login(values.username, values.password);
    if (ok) navigate('/', { replace: true });
  };

  return (
    <div className="flex min-h-screen items-center justify-center bg-background px-4">
      <div className="w-full max-w-sm space-y-6">
        {/* Header */}
        <div className="flex flex-col items-center space-y-2">
          <BrandLogo className="h-12 w-12" />
          <Title level={3} className="!mb-0">
            智能体平台
          </Title>
          <Text type="secondary">登录您的账户</Text>
        </div>

        {/* Form */}
        <Form
          form={form}
          layout="vertical"
          onFinish={handleSubmit}
          scrollToFirstError={{ focus: true }}
          className="space-y-2"
        >
          {passwordChanged && <Alert type="success" showIcon title="密码已更新，请使用新密码登录" />}
          {error && (
            <Alert
              message={error}
              type="error"
              closable
              onClose={clearError}
              showIcon
              className="mb-4"
            />
          )}

          <Form.Item
            name="username"
            label="用户名或邮箱"
            rules={[{ required: true, message: '请输入用户名或邮箱' }]}
          >
            <Input placeholder="alice" size="large" autoComplete="username" spellCheck={false} />
          </Form.Item>

          <Form.Item
            name="password"
            label="密码"
            rules={[{ required: true, message: '请输入密码' }]}
          >
            <Input.Password placeholder="••••••••" size="large" autoComplete="current-password" />
          </Form.Item>

          <Form.Item>
            <Button
              type="primary"
              htmlType="submit"
              size="large"
              loading={isLoading}
              block
            >
              登录
            </Button>
          </Form.Item>
        </Form>

        <div className="text-center">
          <Text type="secondary">
            还没有账户？{' '}
            <Link to="/register">立即注册</Link>
          </Text>
        </div>
        <DesktopServerSettings />
      </div>
    </div>
  );
}
