using System;
using System.Diagnostics;
using System.IO;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

// Display a setup page inside the loader, preserving its HWND and fullscreen state.
sealed class SetupPage {
 readonly Window window;
 readonly DispatcherFrame frame = new DispatcherFrame();
 bool accepted;
 public SetupPage(Window owner) { window=owner; }
 public void Finish(bool ok) { accepted=ok; frame.Continue=false; }
 public void Display(UIElement child) {
  window.Content=new ScrollViewer {
   VerticalScrollBarVisibility=ScrollBarVisibility.Auto,
   Content=new Border { MaxWidth=660,VerticalAlignment=VerticalAlignment.Center,
    HorizontalAlignment=HorizontalAlignment.Center,Child=child,Padding=new Thickness(16) }
  };
 }
 public bool Run(UIElement child,UIElement focus) {
  object previous=window.Content;
  EventHandler close=(s,e)=>Finish(false);
  window.Closed+=close;
  try {
   Display(child);
   window.UpdateLayout();
   focus.Focus();
   Dispatcher.PushFrame(frame);
   return accepted;
  } finally {
   window.Closed-=close;
   if(window.IsVisible)window.Content=previous;
  }
 }
 public static Grid Field(PasswordBox password) {
  var row=new Grid();
  row.ColumnDefinitions.Add(new ColumnDefinition());
  row.ColumnDefinitions.Add(new ColumnDefinition { Width=GridLength.Auto });
  var plain=new TextBox { Visibility=Visibility.Collapsed,FontSize=17,VerticalContentAlignment=VerticalAlignment.Center };
  var reveal=new Button { Content="\uE7B3",FontFamily=new FontFamily("Segoe MDL2 Assets"),
   ToolTip="Показать пароль",Padding=new Thickness(12,6,12,6),Margin=new Thickness(6,0,0,0) };
  Grid.SetColumn(reveal,1);
  row.Children.Add(password);
  row.Children.Add(plain);
  row.Children.Add(reveal);
  reveal.Click+=(s,e)=>{
   if(plain.Visibility==Visibility.Visible) {
    plain.Clear();
    plain.Visibility=Visibility.Collapsed;
    password.Visibility=Visibility.Visible;
    reveal.ToolTip="Показать пароль";
    password.Focus();
   } else {
    plain.Text=password.Password;
    password.Visibility=Visibility.Collapsed;
    plain.Visibility=Visibility.Visible;
    reveal.ToolTip="Скрыть пароль";
    plain.Focus();
    plain.CaretIndex=plain.Text.Length;
   }
  };
  plain.TextChanged+=(s,e)=>{if(plain.IsVisible)password.Password=plain.Text;};
  password.IsEnabledChanged+=(s,e)=>{plain.IsEnabled=reveal.IsEnabled=password.IsEnabled;};
  password.PasswordChanged+=(s,e)=>{if(password.Password.Length==0 && plain.Text.Length!=0)plain.Clear();};
  row.Unloaded+=(s,e)=>plain.Clear();
  return row;
 }
}

sealed class GuestSession : IDisposable {
 readonly Window owner;
 byte[] screenHash, adminHash;
 string directory;
 string browser;
 public GuestSession(Window owner) { this.owner=owner; }

 static byte[] Hash(string text) {
  if(text.Length==0)return null;
  byte[] input=Encoding.UTF8.GetBytes(text);
  try {
   if(input.Length<8 || input.Length>128 || text.IndexOfAny(new[]{'\r','\n','\0'})>=0)
    throw new ArgumentException("Введите от 8 до 128 байт без переноса строки.");
   var algorithm=CryptSharp.Crypter.Sha512;
   return Encoding.ASCII.GetBytes(algorithm.Crypt(input,algorithm.GenerateSalt(60000)));
  } finally {Array.Clear(input,0,input.Length);}
 }
 public bool Configure(bool personal) {
  var page=new SetupPage(owner);
  var panel=new StackPanel { Width=510,Margin=new Thickness(18) };
  var first=new PasswordBox();var repeat=new PasswordBox();
  var admin=new PasswordBox();var confirm=new PasswordBox();
  if(!personal) {
   panel.Children.Add(new TextBlock { Text="Блокировка экрана KDE · по желанию",FontSize=21 });
   AddField(panel,"Пароль на этот сеанс",first);
   AddField(panel,"Повторите пароль",repeat);
  }
  panel.Children.Add(new TextBlock { Text="Администратор Debian · по желанию",FontSize=21,Margin=new Thickness(0,14,0,6) });
  panel.Children.Add(new TextBlock { Text="Пароль sudo также задаёт пароль root внутри Debian до выключения. Оставьте оба поля пустыми для запуска без sudo.",TextWrapping=TextWrapping.Wrap });
  AddField(panel,"Пароль sudo",admin);
  AddField(panel,"Повторите пароль sudo",confirm);
  var status=new TextBlock { Foreground=Brushes.LightSalmon,TextWrapping=TextWrapping.Wrap,Margin=new Thickness(0,10,0,0) };
  panel.Children.Add(status);
  var actions=new System.Windows.Controls.Primitives.UniformGrid { Columns=2 };
  var skip=new Button { Content="Пропустить",Margin=new Thickness(0,8,6,0) };
  var next=new Button { Content="Далее",IsDefault=true,Margin=new Thickness(6,8,0,0) };
  actions.Children.Add(skip);actions.Children.Add(next);panel.Children.Add(actions);
  skip.Click+=(s,e)=>page.Finish(true);
  next.Click+=(s,e)=>{
   if(first.Password!=repeat.Password || admin.Password!=confirm.Password) {
    status.Text="Повторите каждый пароль без ошибок.";return;
   }
   try {
    screenHash=Hash(first.Password);
    adminHash=Hash(admin.Password);
    page.Finish(true);
   } catch(ArgumentException error){status.Text=error.Message;}
  };
  try {return page.Run(panel,personal?admin:first);}
  finally {first.Clear();repeat.Clear();admin.Clear();confirm.Clear();}
 }
 static void AddField(StackPanel panel,string title,PasswordBox input) {
  panel.Children.Add(new TextBlock { Text=title,Margin=new Thickness(0,8,0,4) });
  input.FontSize=17;
  panel.Children.Add(SetupPage.Field(input));
 }
 public bool PickBrowser() {
  var page=new SetupPage(owner);
  return Profile.BrowserPage(page,true,out browser);
 }

 // newc is read by the same guest init as Linux. Never write plaintext to the runtime.
 static void Entry(Stream output,int number,string name,byte[] content) {
  int[] fields={number,0x8180,0,0,1,0,content.Length,0,0,0,0,name.Length+1,0};
  var header=new StringBuilder("070701");
  foreach(int value in fields)header.Append(value.ToString("x8"));
  byte[] bytes=Encoding.ASCII.GetBytes(header.ToString()+name+"\0");
  output.Write(bytes,0,bytes.Length);
  while(output.Position%4!=0)output.WriteByte(0);
  output.Write(content,0,content.Length);
  while(output.Position%4!=0)output.WriteByte(0);
 }
 public void Prepare(ProcessStartInfo start) {
  start.EnvironmentVariables.Remove("POCKETOS_WIN_BOOT");
  if(browser!=null)start.EnvironmentVariables["POCKETOS_BROWSER"]=browser;
  if(screenHash==null && adminHash==null)return;
  ReleaseBoot();
  var acl=new DirectorySecurity();
  acl.SetAccessRuleProtection(true,false);
  acl.AddAccessRule(new FileSystemAccessRule(WindowsIdentity.GetCurrent().User,FileSystemRights.FullControl,
   InheritanceFlags.ContainerInherit|InheritanceFlags.ObjectInherit,PropagationFlags.None,AccessControlType.Allow));
  directory=Path.Combine(Path.GetTempPath(),"PocketOS-"+Guid.NewGuid().ToString("N"));
  Directory.CreateDirectory(directory,acl);
  string image=Path.Combine(directory,"boot.img");
  using(var output=new FileStream(image,FileMode.CreateNew,FileAccess.Write,FileShare.None)) {
   if(screenHash!=null)Entry(output,1,"pocketos-session",screenHash);
   if(adminHash!=null)Entry(output,2,"pocketos-admin",adminHash);
   Entry(output,3,"TRAILER!!!",new byte[0]);
   using(var input=File.OpenRead(Path.Combine(AppDomain.CurrentDomain.BaseDirectory,"system","initrd.img")))input.CopyTo(output);
  }
  start.EnvironmentVariables["POCKETOS_WIN_BOOT"]=image;
 }
 public void ReleaseBoot() {
  if(directory==null)return;
  File.Delete(Path.Combine(directory,"boot.img"));
  Directory.Delete(directory);
  directory=null;
 }
 public void Dispose() {
  if(screenHash!=null)Array.Clear(screenHash,0,screenHash.Length);
  if(adminHash!=null)Array.Clear(adminHash,0,adminHash.Length);
  ReleaseBoot();
 }
}
